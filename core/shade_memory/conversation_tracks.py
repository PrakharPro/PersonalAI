from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, Final
import uuid

MAX_MEMORIES_PER_SHADE: Final[int] = 25
MAX_SOVEREIGN_MEMORIES: Final[int] = 25
MAX_CHAMBER_TURNS: Final[int] = 40
VALID_MEMORY_KINDS: Final[tuple[str, ...]] = (
    "triumph",
    "grievance",
    "rivalry",
    "redemption",
    "edict",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_chamber_conversations(
    raw: Any,
    *,
    max_turns: int = MAX_CHAMBER_TURNS,
) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(raw, dict):
        return {}
    limit = max(1, int(max_turns))
    loaded: dict[str, list[dict[str, Any]]] = {}
    for k, v in raw.items():
        if isinstance(v, list):
            loaded[str(k)] = [dict(m) for m in v if isinstance(m, dict)][-limit:]
    return loaded


def serialize_chamber_conversations(
    conversations: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    max_turns: int = MAX_CHAMBER_TURNS,
) -> dict[str, list[dict[str, Any]]]:
    limit = max(1, int(max_turns))
    return {
        str(k): [dict(m) for m in v[-limit:]]
        for k, v in conversations.items()
    }


def append_chamber_turn(
    conversations: dict[str, list[dict[str, Any]]],
    canon_entity_id: str,
    user_text: str,
    clean_reply: str,
    *,
    stance: str = "accept",
    model: str = "",
    mood_state: str = "",
    ts: str | None = None,
    max_turns: int = MAX_CHAMBER_TURNS,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    if not clean_reply:
        return None
    stamp = ts if ts is not None else _utc_now_iso()
    limit = max(1, int(max_turns))
    user_turn = {
        "id": f"ch_{uuid.uuid4().hex[:8]}",
        "role": "user",
        "content": str(user_text).strip(),
        "ts": stamp,
    }
    assistant_turn = {
        "id": f"ch_{uuid.uuid4().hex[:8]}",
        "role": "assistant",
        "entity_id": canon_entity_id,
        "content": clean_reply,
        "stance": stance,
        "mood_state": mood_state,
        "model": model,
        "ts": stamp,
    }
    conv = conversations.setdefault(canon_entity_id, [])
    conv.append(user_turn)
    conv.append(assistant_turn)
    conversations[canon_entity_id] = conv[-limit:]
    return user_turn, assistant_turn


def record_sovereign_memory_entry(
    memories: list[dict[str, Any]],
    summary: str,
    *,
    ts: str | None = None,
    max_memories: int = MAX_SOVEREIGN_MEMORIES,
) -> list[dict[str, Any]]:
    clean = " ".join(str(summary or "").split()).strip()[:200]
    if not clean:
        return memories
    stamp = ts if ts is not None else _utc_now_iso()
    limit = max(1, int(max_memories))
    memories.append({"id": f"sov_{uuid.uuid4().hex[:6]}", "ts": stamp, "summary": clean})
    return memories[-limit:]


def record_shade_memory_entry(
    shade: dict[str, Any],
    *,
    kind: str,
    summary: str,
    weight: int = 5,
    actors: Sequence[str] = (),
    pinned: bool | None = None,
    ts: str | None = None,
    max_memories: int = MAX_MEMORIES_PER_SHADE,
) -> dict[str, Any]:
    clean_kind = kind if kind in VALID_MEMORY_KINDS else "edict"
    clean_sum = " ".join(str(summary or "").split()).strip()[:200]
    is_pinned = bool(weight >= 8) if pinned is None else bool(pinned)
    stamp = ts if ts is not None else _utc_now_iso()
    limit = max(1, int(max_memories))
    mems: list[dict[str, Any]] = shade.setdefault("memories", [])

    # Routine win folding
    if clean_kind == "triumph" and weight <= 5 and mems:
        last = mems[-1]
        if (
            last.get("kind") == "triumph"
            and int(last.get("weight") or 0) <= 5
            and not last.get("pinned")
        ):
            cnt = int(last.get("count") or 1) + 1
            last["count"] = cnt
            last["ts"] = stamp
            last["summary"] = f"Completed {cnt} consecutive clean orders (latest: {clean_sum[:100]})"
            return last

    entry = {
        "id": f"mem_{uuid.uuid4().hex[:6]}",
        "ts": stamp,
        "kind": clean_kind,
        "weight": int(weight),
        "pinned": is_pinned,
        "count": 1,
        "actors": [str(a) for a in actors] or [shade["id"]],
        "summary": clean_sum,
    }
    mems.append(entry)

    # Salience-preserving eviction
    while len(mems) > limit:
        unpinned = [i for i, m in enumerate(mems) if not m.get("pinned")]
        if unpinned:
            victim_idx = min(unpinned, key=lambda i: (int(mems[i].get("weight") or 0), i))
        else:
            victim_idx = 0
        mems.pop(victim_idx)
    return entry


def rank_shade_memories(
    memories: Sequence[Mapping[str, Any]] | None,
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    if not memories or limit <= 0:
        return []
    ranked = sorted(
        memories,
        key=lambda m: (bool(m.get("pinned")), int(m.get("weight") or 0), str(m.get("ts") or "")),
        reverse=True,
    )
    return [dict(m) for m in ranked[:limit]]


def format_transcript_tail(
    transcript: Sequence[Mapping[str, Any]],
    entity_name_fn: Callable[[str], str],
    *,
    limit: int = 8,
    max_text_chars: int | None = None,
    default_stance: str = "",
) -> str:
    lines: list[str] = []
    for t in transcript[-max(1, int(limit)):]:
        speaker = entity_name_fn(str(t["speaker_id"]))
        stance_val = t.get("stance", default_stance) if default_stance else t.get("stance")
        stance_part = f" [{stance_val}]" if stance_val else ""
        text = str(t["text"])
        if max_text_chars is not None:
            text = text[:max_text_chars]
        lines.append(f"- {speaker}{stance_part}: {text}")
    return "\n".join(lines)


def format_chamber_directives_block(
    chamber_directives: Sequence[Mapping[str, Any]],
    entity_name_fn: Callable[[str], str],
    *,
    intervention_note: str = "",
    intervention_actor: str = "heavenly_principles",
    limit: int = 4,
) -> str:
    if chamber_directives:
        d_lines: list[str] = []
        for d in chamber_directives[-max(1, int(limit)):]:
            d_actor = str(d.get("actor") or "heavenly_principles")
            d_txt = str(d.get("text") or "").strip()
            if not d_txt:
                continue
            label = (
                "THE USER (PRIMORDIAL VOICE)"
                if d_actor == "user"
                else (
                    "THE HEAVENLY PRINCIPLES"
                    if d_actor == "heavenly_principles"
                    else entity_name_fn(d_actor)
                )
            )
            d_lines.append(f"- {label}: {d_txt}")
        if d_lines:
            return (
                "[CHAMBER INTERJECTIONS & USER DIRECTIVES — ALL SPEAKERS MUST ADDRESS]:\n"
                + "\n".join(d_lines)
                + "\n"
            )
        return ""
    if intervention_note:
        return (
            f"THE USER ADDRESSED THE CHAMBER: {intervention_note}\n"
            if intervention_actor == "user"
            else f"THE HEAVENLY PRINCIPLES RULED: {intervention_note}\n"
        )
    return ""


def build_conclave_turn_prompt(
    *,
    topic: str,
    round_num: int,
    purpose: str,
    is_sovereign: bool,
    transcript_tail: Sequence[Mapping[str, Any]],
    entity_name_fn: Callable[[str], str],
    chamber_directives: Sequence[Mapping[str, Any]] = (),
    intervention_note: str = "",
    intervention_actor: str = "heavenly_principles",
    rejected_names: Sequence[str] = (),
    throne_brief: str = "",
) -> str:
    tail_txt = format_transcript_tail(transcript_tail, entity_name_fn, limit=8)
    round_guidance = (
        "Round 1: Stake your distinct initial position in 1–2 crisp sentences (<= 65 words). "
        + (f"Note that {', '.join(rejected_names)} declined to attend if relevant. " if rejected_names else "")
        if round_num <= 1
        else "Engage DIRECTLY with a specific claim made by another speaker in the transcript above — challenge, refine, or disagree. Do NOT repeat your earlier turn."
    )
    iv_hdr = format_chamber_directives_block(
        chamber_directives,
        entity_name_fn,
        intervention_note=intervention_note,
        intervention_actor=intervention_actor,
        limit=4,
    )
    closing = (
        "Speak directly in 2–3 sharp, combative sentences with sovereign intellect (zero *asterisk* actions)."
        if is_sovereign
        else "Begin with at most one `<shade-stance stance=\"accept|obey|negotiate|reluctant|refuse|rebel|appeal\"/>` tag (never repeat it, never emit `<|...|>`), then reply in 1–2 crisp sentences strictly in your voice (<= 65 words, zero *asterisk* actions, zero fluff)."
    )
    return (
        f"Chamber topic: {topic} (Round {round_num}, purpose: {purpose}).\n"
        + (f"{throne_brief}\n" if throne_brief else "")
        + (f"Transcript so far:\n{tail_txt}\n" if tail_txt else "")
        + iv_hdr
        + f"{round_guidance}\n"
        + closing
    )


def next_transcript_position(
    transcript: Sequence[Mapping[str, Any]] | None,
    *,
    increment_round: bool = True,
) -> tuple[int, int]:
    items = transcript or ()
    if increment_round:
        rnd = max((int(t.get("round") or 1) for t in items), default=0) + 1
        seq = max((int(t.get("turn_seq") or 0) for t in items), default=len(items)) + 1
    else:
        rnd = max((int(t.get("round") or 1) for t in items), default=1)
        seq = max((int(t.get("turn_seq") or 0) for t in items), default=len(items))
    return rnd, seq


def build_user_conclave_turn(
    text: str,
    *,
    round_num: int,
    turn_seq: int,
    ts: str | None = None,
) -> dict[str, Any]:
    return {
        "round": round_num,
        "turn_seq": turn_seq,
        "ts": ts if ts is not None else _utc_now_iso(),
        "speaker_id": "user",
        "mood_state": "primordial",
        "stance": "decree",
        "tier": "user",
        "provider": "user",
        "model": "primordial-voice",
        "tokens_in": 0,
        "tokens_out": 0,
        "text": text,
    }
