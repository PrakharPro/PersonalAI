from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final

from core.shade_memory.memory_tracks import (
    SHADE_PERSONALITY_TRAITS,
    ShadeMemoryTrack,
    _clean_text,
)

DIALOGUE_TONE_PROFILES: Final[dict[str, str]] = {
    "calculating": "Weigh every concession like a trap; state the cost before offering cooperation.",
    "vindictive": "Recall past slights sharply and make the offender answer for the record.",
    "imperial": "Speak with clipped authority, reminding peers of standing and precedent.",
    "scheming": "Hint at leverage or future alliances without exposing your full hand.",
    "sardonic": "Deliver dry, incisive irony aimed at hollow rhetoric or repetition.",
    "guarded": "Offer minimal commitment and demand verifiable proof before aligning.",
    "triumphant": "Claim the high ground calmly and tie today's issue to your prior wins.",
    "stoic": "Keep rhetoric austere, measured, and anchored strictly to enduring principles.",
}

_SHADE_VOICE_LINES: Final[dict[str, dict[str, str]]] = {
    "reason": {
        "calculating": "Premise {rnd}: isolate the invariant governing [{topic}] and price its failure modes before mutating code.",
        "vindictive": "Premise {rnd}: I remember the last sloppy compromise — prove the invariant for [{topic}] or step aside.",
        "sardonic": "Premise {rnd}: remarkable how often [{topic}] is debated without a single falsifiable claim.",
        "stoic": "Premise {rnd}: define the constraint behind [{topic}] cleanly; rhetoric yields nothing to logic.",
    },
    "space": {
        "calculating": "Round {rnd}: stop debating [{topic}] in RAM — show the live diff, port, and exit code.",
        "vindictive": "Round {rnd}: talk is cheap after prior wreckage; prove [{topic}] works on disk right now.",
        "guarded": "Round {rnd}: I will not clear [{topic}] until pytest and the workspace diff confirm zero drift.",
        "stoic": "Round {rnd}: ground [{topic}] in concrete files, tests, and observable state.",
    },
    "time": {
        "calculating": "Checkpoint (r{rnd}): the ledger links [{topic}] to earlier trajectories; pick the branch that survives rollback.",
        "vindictive": "Checkpoint (r{rnd}): memory forgets nothing — [{topic}] repeats old mistakes unless we seal the regression.",
        "scheming": "Checkpoint (r{rnd}): log [{topic}] carefully; today's concession becomes tomorrow's precedent.",
        "stoic": "Checkpoint (r{rnd}): I have anchored [{topic}] against prior commits and historical patterns.",
    },
    "life": {
        "calculating": "Round {rnd}: [{topic}] calls for a clean, reusable module rather than another brittle patch.",
        "triumphant": "Round {rnd}: my prior designs held — extend that discipline and forge [{topic}] properly.",
        "imperial": "Round {rnd}: let the chamber build something durable for [{topic}], not patchwork compromises.",
        "stoic": "Round {rnd}: shape [{topic}] into a clean helper that strengthens the whole architecture.",
    },
    "death": {
        "calculating": "Probe {rnd}: [{topic}] lives only if it survives rollback, boundary, and leak audits.",
        "vindictive": "Probe {rnd}: after what passed earlier, I demand hard verification before [{topic}] gets mercy.",
        "guarded": "Probe {rnd}: show me failing edges closed and tests green before trusting [{topic}].",
        "stoic": "Probe {rnd}: strip [{topic}] down to what can be proven and audited.",
    },
    "economy": {
        "calculating": "Ledger check (r{rnd}): execute [{topic}] with lean direct slices inside the soft cap.",
        "scheming": "Ledger check (r{rnd}): conserve your quota on [{topic}] — favors are cheaper when spent deliberately.",
        "sardonic": "Ledger check (r{rnd}): everyone wants grand scope on [{topic}] until the token bill lands on my desk.",
        "stoic": "Ledger check (r{rnd}): keep [{topic}] tight, budgeted, and petitioned transparently if scope grows.",
    },
}


def select_dialogue_tone(
    track: ShadeMemoryTrack,
    *,
    mood_state: str = "focused",
    attendees: Sequence[str] = (),
    round_num: int = 1,
    resentment: int = 0,
    pride: int = 50,
) -> str:
    att_set = {str(a).strip().lower() for a in attendees if a}
    candidates: list[str] = []
    if att_set and any(gid in att_set for gid in track.grudges):
        candidates.extend(("vindictive", "sardonic", "guarded"))
    if mood_state in ("bitter_exile", "stung") or resentment >= 45:
        candidates.extend(("vindictive", "guarded", "sardonic"))
    elif mood_state in ("sovereign_pride", "vindicated") or pride >= 80:
        candidates.extend(("imperial", "triumphant", "calculating"))
    elif mood_state == "guarded":
        candidates.extend(("guarded", "scheming", "calculating"))
    if att_set and any(aid in att_set for aid in track.alliances):
        candidates.extend(("scheming", "triumphant"))
    by_shade = {
        "economy": ("scheming", "sardonic", "calculating"),
        "reason": ("calculating", "stoic", "sardonic"),
        "time": ("calculating", "stoic", "sardonic"),
        "life": ("imperial", "triumphant", "scheming"),
        "death": ("guarded", "vindictive", "stoic"),
    }
    candidates.extend(by_shade.get(track.shade_id, ("calculating", "guarded", "stoic")))
    deduped = list(dict.fromkeys(t for t in candidates if t in DIALOGUE_TONE_PROFILES)) or ["stoic", "calculating"]
    if round_num > 1 and len(deduped) > 1:
        shift = (round_num - 1) % len(deduped)
        deduped = deduped[shift:] + deduped[:shift]
    return next((t for t in deduped if t != track.last_dialogue_tone), deduped[0])


def build_shade_persona_prompt(
    shade_id: str,
    track: ShadeMemoryTrack,
    *,
    shade_state: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    st, ctx = shade_state or {}, context or {}
    raw_att = ctx.get("attendees")
    attendees = (
        [str(a) for a in raw_att]
        if isinstance(raw_att, Sequence) and not isinstance(raw_att, (str, bytes))
        else []
    )
    active_rival = str(ctx.get("active_rival") or "").strip().lower()
    if active_rival and active_rival not in attendees:
        attendees.append(active_rival)
    tone = select_dialogue_tone(
        track,
        mood_state=str(st.get("mood_state") or "focused"),
        attendees=attendees,
        round_num=max(1, int(ctx.get("round_num") or 1)),
        resentment=int(st.get("resentment") or 0),
        pride=int(st.get("pride") or 50),
    )
    att_set = {a.lower() for a in attendees}
    traits = ", ".join(track.personality_traits or SHADE_PERSONALITY_TRAITS.get(shade_id, ()))
    lines = [
        "[CROSS-CONCLAVE MEMORY TRACK & PERSONALITY PROMPT]",
        f"- Conclaves Attended: {track.conclaves_attended}",
        f"- Personality Traits: {traits}",
        f"- Active Dialogue Tone: `{tone}` — {DIALOGUE_TONE_PROFILES[tone]}",
    ]
    if track.grudges:
        g_parts = [
            f"{gid} (intensity {info.get('intensity', 0)}): {info.get('reason') or 'past clash'}"
            + (" [PRESENT IN CHAMBER]" if gid in att_set else "")
            for gid, info in list(track.grudges.items())[:4]
        ]
        lines.append("- Active Grudges: " + "; ".join(g_parts))
    if track.alliances:
        a_parts = [
            f"{aid} (strength {info.get('intensity', 0)}): {info.get('reason') or 'aligned vote'}"
            + (" [PRESENT IN CHAMBER]" if aid in att_set else "")
            for aid, info in list(track.alliances.items())[:4]
        ]
        lines.append("- Active Alliances: " + "; ".join(a_parts))
    if track.notable_decisions:
        d_parts = [
            f"[{d.get('outcome', 'completed')}] {d.get('topic', '')}"
            + (f" ({d.get('summary')})" if d.get("summary") else "")
            for d in track.notable_decisions[-3:]
        ]
        lines.append("- Recent Notable Decisions: " + " | ".join(d_parts))
    return "\n".join(lines), tone


def render_memory_flavored_offline_turn(
    shade_id: str,
    shade_name: str,
    track: ShadeMemoryTrack,
    *,
    topic: str,
    round_num: int,
    mood_state: str,
    attendees: Sequence[str] = (),
    rejected_names: Sequence[str] = (),
    intervention_note: str = "",
    stripped_note: str = "",
    entity_name_fn: Callable[[str], str] | None = None,
) -> tuple[str, str]:
    label_fn = entity_name_fn or (lambda x: x)
    tone = select_dialogue_tone(track, mood_state=mood_state, attendees=attendees, round_num=round_num)
    if intervention_note:
        return (
            f"Understood before the Throne ({mood_state}, {tone}). Regarding [{intervention_note[:60]}], "
            f"{shade_name} aligns execution on [{topic[:50]}]{stripped_note}.",
            tone,
        )
    rej_prefix = f"{', '.join(rejected_names)} declined, predictably. " if (round_num == 1 and rejected_names) else ""
    att_set = {str(a).strip().lower() for a in attendees if a}
    present_grudge = next((gid for gid in track.grudges if gid in att_set), None)
    present_ally = next((aid for aid in track.alliances if aid in att_set), None)
    if present_grudge:
        callback = f" Given our unresolved clash with {label_fn(present_grudge)}, I expect rigor."
    elif present_ally:
        callback = f" Standing with {label_fn(present_ally)} on this line."
    elif track.notable_decisions:
        callback = f" (Echoing [{_clean_text(track.notable_decisions[-1].get('topic'), 36)}].)"
    else:
        callback = ""
    voice_map = _SHADE_VOICE_LINES.get(shade_id, _SHADE_VOICE_LINES["death"])
    template = voice_map.get(tone) or voice_map.get("stoic") or next(iter(voice_map.values()))
    return f"{rej_prefix}{template.format(rnd=round_num, topic=topic[:55])}{callback} ({mood_state}/{tone}){stripped_note}", tone
