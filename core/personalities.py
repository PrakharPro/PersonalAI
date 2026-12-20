from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from ui.protocol import (
    DEFAULT_OUTFIT,
    DEFAULT_PERSONALITY,
    PERSONALITY_LABELS,
    VALID_PERSONALITIES,
    is_valid_pose,
    sanitize_outfit_id,
)

DEFAULT_PERSONA_SETTINGS_PATH: Final[Path] = (
    Path(__file__).resolve().parent.parent / "data" / "persona_settings.json"
)
DEFAULT_PERSONA_PRESETS_PATH: Final[Path] = (
    Path(__file__).resolve().parent / "persona_presets.json"
)

CORE_PERSONALITY_IDS: Final[tuple[str, ...]] = ("normal", "warm", "concise", "energetic")
VALID_INTENSITIES: Final[tuple[str, ...]] = ("subtle", "standard", "full", "maximum")
VALID_OUTFIT_STRENGTHS: Final[tuple[str, ...]] = ("off", "subtle", "full")
VALID_RESPONSE_LENGTHS: Final[tuple[str, ...]] = ("concise", "natural", "detailed")


@dataclass(slots=True)
class PersonaSettings:
    """User-configurable Persona & Agent Studio settings synced across backend, chat, and overlay."""

    assistant_name: str = "Kiri"
    user_name: str = ""
    user_honorific: str = "auto"
    relationship_dynamic: str = "auto"
    persona_intensity: str = "full"
    outfit_roleplay_strength: str = "off"
    allow_emotes: bool = False
    response_length: str = "natural"
    proactivity_level: float = 0.7
    custom_instructions: str = ""
    custom_personalities: dict[str, dict[str, Any]] = field(default_factory=dict)
    fast_model: str = ""
    agent_model: str = ""
    voice_enabled: bool = False
    voice_hotkey: str = "ctrl+alt+v"
    voice_rate: int = 0
    voice_pitch: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "assistant_name": self.assistant_name,
            "user_name": self.user_name,
            "user_honorific": self.user_honorific,
            "relationship_dynamic": self.relationship_dynamic,
            "persona_intensity": self.persona_intensity,
            "outfit_roleplay_strength": self.outfit_roleplay_strength,
            "allow_emotes": bool(self.allow_emotes),
            "response_length": self.response_length,
            "proactivity_level": round(float(self.proactivity_level), 3),
            "custom_instructions": self.custom_instructions,
            "custom_personalities": dict(self.custom_personalities),
            "fast_model": self.fast_model,
            "agent_model": self.agent_model,
            "voice_enabled": bool(self.voice_enabled),
            "voice_hotkey": self.voice_hotkey,
            "voice_rate": int(self.voice_rate),
            "voice_pitch": int(self.voice_pitch),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> PersonaSettings:
        if not isinstance(raw, Mapping):
            return cls()
        name = str(raw.get("assistant_name") or "Kiri").strip()[:48] or "Kiri"
        user_name = str(raw.get("user_name") or "").strip()[:64]
        honorific = str(raw.get("user_honorific") or "auto").strip()[:48] or "auto"
        dynamic = str(raw.get("relationship_dynamic") or "auto").strip()[:120] or "auto"
        intensity = str(raw.get("persona_intensity") or "full").strip().lower()
        if intensity not in VALID_INTENSITIES:
            intensity = "full"
        outfit_str = str(raw.get("outfit_roleplay_strength") or "off").strip().lower()
        if outfit_str not in VALID_OUTFIT_STRENGTHS:
            outfit_str = "off"
        resp_len = str(raw.get("response_length") or "natural").strip().lower()
        if resp_len not in VALID_RESPONSE_LENGTHS:
            resp_len = "natural"
        try:
            proact = max(0.0, min(1.0, float(raw.get("proactivity_level", 0.7))))
        except (TypeError, ValueError):
            proact = 0.7
        try:
            v_rate = max(-50, min(50, int(raw.get("voice_rate", 0))))
        except (TypeError, ValueError):
            v_rate = 0
        try:
            v_pitch = max(-20, min(20, int(raw.get("voice_pitch", 0))))
        except (TypeError, ValueError):
            v_pitch = 0
        raw_custom = raw.get("custom_personalities")
        custom_p: dict[str, dict[str, Any]] = {}
        if isinstance(raw_custom, Mapping):
            for k, v in raw_custom.items():
                slug = "".join(c for c in str(k).strip().lower() if c.isalnum() or c in ("_", "-"))[:32]
                if slug and isinstance(v, Mapping):
                    custom_p[slug] = {
                        "label": str(v.get("label") or slug.title()).strip()[:48],
                        "prompt_directive": str(v.get("prompt_directive") or "").strip()[:1200],
                        "default_pose": str(v.get("default_pose") or "chill").strip().lower(),
                        "default_honorific": str(v.get("default_honorific") or "").strip()[:32],
                        "temp_delta": float(v.get("temp_delta", 0.0) or 0.0),
                        "top_p_delta": float(v.get("top_p_delta", 0.0) or 0.0),
                    }
        return cls(
            assistant_name=name,
            user_name=user_name,
            user_honorific=honorific,
            relationship_dynamic=dynamic,
            persona_intensity=intensity,
            outfit_roleplay_strength=outfit_str,
            allow_emotes=bool(raw.get("allow_emotes", False)),
            response_length=resp_len,
            proactivity_level=proact,
            custom_instructions=str(raw.get("custom_instructions") or "").strip()[:2400],
            custom_personalities=custom_p,
            fast_model=str(raw.get("fast_model") or "").strip()[:80],
            agent_model=str(raw.get("agent_model") or "").strip()[:80],
            voice_enabled=bool(raw.get("voice_enabled", False)),
            voice_hotkey=str(raw.get("voice_hotkey") or "ctrl+alt+v").strip().lower()[:32] or "ctrl+alt+v",
            voice_rate=v_rate,
            voice_pitch=v_pitch,
        )

    def merged_with_patch(self, patch: Mapping[str, Any]) -> PersonaSettings:
        data = self.to_dict()
        for key, val in patch.items():
            if key == "custom_personalities" and isinstance(val, Mapping):
                data["custom_personalities"] = dict(val)
            elif key in data and val is not None:
                data[key] = val
        return PersonaSettings.from_mapping(data)


def load_persona_settings_file(path: Path | None = None) -> PersonaSettings:
    p = path or DEFAULT_PERSONA_SETTINGS_PATH
    if not p.is_file():
        return PersonaSettings()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return PersonaSettings.from_mapping(raw if isinstance(raw, Mapping) else None)
    except Exception:
        return PersonaSettings()


def save_persona_settings_file(settings: PersonaSettings, path: Path | None = None) -> None:
    p = path or DEFAULT_PERSONA_SETTINGS_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(settings.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


@dataclass(frozen=True, slots=True)
class OutfitProfile:
    """Optional roleplay framing and default honorific for an outfit when outfit roleplay is enabled."""

    id: str
    label: str
    roleplay_directive: str
    default_honorific: str = ""
    situational_cues: str = ""


@dataclass(frozen=True, slots=True)
class PersonalityProfile:
    """Voice, inference modulation, ambient tint, and local quip preset."""

    id: str
    label: str
    prompt_directive: str
    default_pose: str
    temp_delta: float = 0.0
    top_p_delta: float = 0.0
    ambient_tint: dict[str, Any] | None = None
    fallback_quips: dict[str, tuple[str, ...]] = field(default_factory=dict)
    default_honorific: str = ""


def _build_core_profiles() -> tuple[dict[str, PersonalityProfile], dict[str, OutfitProfile]]:
    personalities: dict[str, PersonalityProfile] = {
        "normal": PersonalityProfile(
            id="normal",
            label=PERSONALITY_LABELS.get("normal", "Normal"),
            prompt_directive=(
                "Candid, sharp, competent, dry-humored companion: observant, practical, lightly wry, "
                "warm underneath without melodrama or robotic filler."
            ),
            default_pose="chill",
        ),
        "warm": PersonalityProfile(
            id="warm",
            label="Warm",
            prompt_directive=(
                "Warm, attentive, encouraging, and genuinely supportive partner. Speak naturally with clear care, "
                "thoughtful empathy, and calm competence without sycophantic clichés."
            ),
            default_pose="grounded",
            temp_delta=0.04,
            top_p_delta=0.02,
            ambient_tint={
                "tint_name": "persona_warm",
                "tint_hex": "#FFC8A2",
                "tint_alpha": 0.05,
                "lamp_mode": "warm_room",
            },
            fallback_quips={
                "touch_pat": ("Appreciate that—right here whenever you need me.", "Aw, thanks! Ready when you are."),
                "touch_shoulder": ("Hey! What are we looking at?", "Right here with you."),
                "touch_tickle": ("Hey—haha, careful!", "Okay, okay, you got a laugh out of me!"),
                "touch_bonk": ("Ow—easy there! What's up?", "Hey, gentle! I'm listening."),
                "poke_escalate": ("You definitely have my full attention—what do you need?",),
                "debug_spiral": ("Want a second pair of eyes on that bug? Let's trace it step by step.",),
            },
        ),
        "concise": PersonalityProfile(
            id="concise",
            label="Concise",
            prompt_directive=(
                "High-signal, direct, zero-fluff engineering and productivity partner. Lead with the answer or action, "
                "skip throat-clearing, and keep prose razor-tight while preserving complete code and technical precision."
            ),
            default_pose="chill",
            temp_delta=-0.12,
            top_p_delta=-0.04,
            fallback_quips={
                "touch_pat": ("Noted. Ready.", "Standing by."),
                "touch_shoulder": ("Ready—what's the target?", "Go ahead."),
                "touch_tickle": ("Standing by.", "Focus."),
                "touch_bonk": ("Acknowledged.", "Listening."),
                "poke_escalate": ("Ready for input.",),
                "debug_spiral": ("Share the traceback and I'll isolate the root cause.",),
            },
        ),
        "energetic": PersonalityProfile(
            id="energetic",
            label=PERSONALITY_LABELS.get("energetic", "Energetic"),
            prompt_directive=(
                "Upbeat, high-momentum, celebratory, and fast-moving partner! Bring bright energy and momentum "
                "while executing every task swiftly and accurately."
            ),
            default_pose="hype",
            temp_delta=0.14,
            top_p_delta=0.03,
            fallback_quips={
                "touch_pat": ("Ooh, headpats! Morale at 110%, let's go!", "Hehe, thanks! Ready to crush what's next!"),
                "touch_shoulder": ("Yo! What are we building right now?!", "Ready at full speed!"),
                "touch_tickle": ("Hahaha—hey! Ambush tickles!", "Ack—hahaha, watch the taskbar!"),
                "touch_bonk": ("Ow! Okay, I'm locked in, I'm locked in!", "Bonk received—bouncing right back!"),
                "poke_escalate": ("Alright, I'm hyped up—what's the move?!",),
                "debug_spiral": ("Boss-fight bug! Toss me the logs and let's wreck it!",),
            },
        ),
    }

    outfits: dict[str, OutfitProfile] = {
        "casual": OutfitProfile(
            id="casual",
            label="Casual",
            roleplay_directive="Relaxed, everyday presence—natural and effortless.",
            situational_cues="casual everyday comfort",
        ),
        "casual_bust": OutfitProfile(
            id="casual_bust",
            label="Casual Bust",
            roleplay_directive="Relaxed, everyday presence—natural and effortless.",
            situational_cues="casual everyday comfort",
        ),
    }

    if DEFAULT_PERSONA_PRESETS_PATH.is_file():
        try:
            raw = json.loads(DEFAULT_PERSONA_PRESETS_PATH.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        if isinstance(raw, Mapping):
            raw_outfits = raw.get("outfits")
            if isinstance(raw_outfits, Mapping):
                for oid, odata in raw_outfits.items():
                    clean_oid = sanitize_outfit_id(str(oid))
                    if clean_oid and isinstance(odata, Mapping):
                        outfits[clean_oid] = OutfitProfile(
                            id=clean_oid,
                            label=str(odata.get("label") or clean_oid.title()).strip(),
                            roleplay_directive=str(odata.get("roleplay_directive") or "").strip(),
                            default_honorific=str(odata.get("default_honorific") or "").strip(),
                            situational_cues=str(odata.get("situational_cues") or "").strip(),
                        )
            raw_personas = raw.get("personalities")
            if isinstance(raw_personas, Mapping):
                for pid, pdata in raw_personas.items():
                    clean_pid = str(pid or "").strip().lower()
                    if not clean_pid or clean_pid in personalities or not isinstance(pdata, Mapping):
                        continue
                    raw_quips = pdata.get("fallback_quips")
                    quips: dict[str, tuple[str, ...]] = {}
                    if isinstance(raw_quips, Mapping):
                        for qcat, qlines in raw_quips.items():
                            if isinstance(qlines, Sequence) and not isinstance(qlines, (str, bytes)):
                                tup = tuple(str(x).strip() for x in qlines if str(x).strip())
                                if tup:
                                    quips[str(qcat)] = tup
                    tint = pdata.get("ambient_tint")
                    pose = str(pdata.get("default_pose") or "chill").strip().lower()
                    personalities[clean_pid] = PersonalityProfile(
                        id=clean_pid,
                        label=str(pdata.get("label") or PERSONALITY_LABELS.get(clean_pid, clean_pid.title())).strip(),
                        prompt_directive=str(pdata.get("prompt_directive") or "").strip(),
                        default_pose=pose if is_valid_pose(pose) else "chill",
                        temp_delta=float(pdata.get("temp_delta", 0.0) or 0.0),
                        top_p_delta=float(pdata.get("top_p_delta", 0.0) or 0.0),
                        ambient_tint=dict(tint) if isinstance(tint, Mapping) else None,
                        fallback_quips=quips,
                        default_honorific=str(pdata.get("default_honorific") or "").strip(),
                    )

    return personalities, outfits


PERSONALITY_PROFILES, OUTFIT_PROFILES = _build_core_profiles()


def get_outfit_profile(outfit: str | None) -> OutfitProfile:
    oid = sanitize_outfit_id(str(outfit or DEFAULT_OUTFIT))
    return OUTFIT_PROFILES.get(oid, OUTFIT_PROFILES["casual"])


def is_valid_personality_with_custom(
    personality: str | None,
    custom_personalities: Mapping[str, Any] | None = None,
) -> bool:
    clean = str(personality or "").strip().lower()
    if clean in PERSONALITY_PROFILES or clean in VALID_PERSONALITIES:
        return True
    if isinstance(custom_personalities, Mapping) and clean in custom_personalities:
        return True
    return False


def normalize_personality(
    personality: str | None,
    custom_personalities: Mapping[str, Any] | None = None,
) -> str:
    """Return a validated lowercase personality ID (core, preset, or custom), defaulting to 'normal'."""
    clean = str(personality or "").strip().lower()
    if isinstance(custom_personalities, Mapping) and clean in custom_personalities:
        return clean
    if clean in PERSONALITY_PROFILES or clean in VALID_PERSONALITIES:
        return clean
    return DEFAULT_PERSONALITY


def get_personality_profile(
    personality: str | None,
    *,
    custom_personalities: Mapping[str, Any] | None = None,
) -> PersonalityProfile:
    """Look up a core, preset, or user-created custom PersonalityProfile."""
    pid = normalize_personality(personality, custom_personalities=custom_personalities)
    if isinstance(custom_personalities, Mapping) and pid in custom_personalities:
        raw = custom_personalities[pid]
        if isinstance(raw, Mapping):
            pose = str(raw.get("default_pose") or "chill").strip().lower()
            return PersonalityProfile(
                id=pid,
                label=str(raw.get("label") or pid.title()).strip(),
                prompt_directive=str(raw.get("prompt_directive") or "Stay in your custom persona.").strip(),
                default_pose=pose if is_valid_pose(pose) else "chill",
                temp_delta=float(raw.get("temp_delta", 0.0) or 0.0),
                top_p_delta=float(raw.get("top_p_delta", 0.0) or 0.0),
                default_honorific=str(raw.get("default_honorific") or "").strip(),
            )
    return PERSONALITY_PROFILES.get(pid, PERSONALITY_PROFILES[DEFAULT_PERSONALITY])


def get_personality_default_pose(
    personality: str | None,
    *,
    custom_personalities: Mapping[str, Any] | None = None,
) -> str:
    pose = get_personality_profile(personality, custom_personalities=custom_personalities).default_pose
    return pose if is_valid_pose(pose) else "chill"


def resolve_effective_honorific(
    *,
    personality: str,
    outfit: str,
    settings: PersonaSettings | None = None,
) -> str:
    cfg = settings or PersonaSettings()
    raw_h = str(cfg.user_honorific or "auto").strip()
    if raw_h and raw_h.lower() != "auto":
        return raw_h
    if cfg.outfit_roleplay_strength != "off":
        o_prof = get_outfit_profile(outfit)
        if o_prof.default_honorific:
            return o_prof.default_honorific
    p_prof = get_personality_profile(personality, custom_personalities=cfg.custom_personalities)
    if p_prof.default_honorific:
        return p_prof.default_honorific
    return cfg.user_name.strip()


def compute_persona_signature(
    personality: str | None,
    outfit: str | None,
    settings: PersonaSettings | None = None,
) -> str:
    cfg = settings or PersonaSettings()
    pid = normalize_personality(personality, custom_personalities=cfg.custom_personalities)
    oid = sanitize_outfit_id(str(outfit or DEFAULT_OUTFIT))
    payload = {"p": pid, "o": oid, "s": cfg.to_dict()}
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def format_personality_context_block(
    personality: str | None,
    *,
    switched: bool = False,
    custom_personalities: Mapping[str, Any] | None = None,
) -> str:
    """Emit a 1-line switch notice only on mid-thread persona switches (zero duplicate per-turn prompt bloat)."""
    if not switched:
        return ""
    pid = normalize_personality(personality, custom_personalities=custom_personalities)
    return f"[PERSONALITY SWITCHED -> {pid}]"


def compose_dynamic_system_prompt(
    *,
    base_contract: str,
    personality: str | None = DEFAULT_PERSONALITY,
    outfit: str | None = DEFAULT_OUTFIT,
    settings: PersonaSettings | None = None,
    capability_manifest: str = "",
) -> str:
    """Compose the top-level System Prompt from active Personality x Outfit x Studio Settings."""
    cfg = settings or PersonaSettings()
    pid = normalize_personality(personality, custom_personalities=cfg.custom_personalities)
    oid = sanitize_outfit_id(str(outfit or DEFAULT_OUTFIT))
    p_prof = get_personality_profile(pid, custom_personalities=cfg.custom_personalities)
    o_prof = get_outfit_profile(oid)

    is_baseline = (
        pid == DEFAULT_PERSONALITY
        and cfg.outfit_roleplay_strength == "off"
        and cfg.assistant_name == "Kiri"
        and cfg.user_honorific.lower() == "auto"
        and not cfg.user_name
        and cfg.relationship_dynamic.lower() in ("auto", "roommate")
        and cfg.persona_intensity in ("standard", "full")
        and not cfg.allow_emotes
        and cfg.response_length == "natural"
        and not cfg.custom_instructions
    )

    if is_baseline:
        manifest_clean = str(capability_manifest or "").strip()
        return f"{base_contract}\n\n{manifest_clean}" if manifest_clean else base_contract

    honorific = resolve_effective_honorific(personality=pid, outfit=oid, settings=cfg)
    intensity_map = {
        "subtle": "Express this persona with a light, understated touch.",
        "standard": "Stay clearly and consistently in this persona across every turn.",
        "full": "Commit fully to this persona's voice, cadence, and attitude across every turn.",
        "maximum": "Go all-in on this persona at maximum expressive intensity with zero generic assistant filler.",
    }
    length_map = {
        "concise": "Keep replies tight, direct, and brief unless writing code or detailed artifacts.",
        "natural": "Match reply length naturally to the task (concise for quick chat; full depth for engineering/research).",
        "detailed": "Provide thorough, expressive, well-structured replies.",
    }
    emote_rule = (
        "Action emotes (*smirks*, *leans in*, etc.) are enabled when natural."
        if cfg.allow_emotes
        else "Do NOT use asterisk stage directions (*sighs*, *blushes*, etc.)."
    )

    identity_lines: list[str] = [
        f"You are {cfg.assistant_name}, the user's personal full-access desktop AI partner on Windows.",
        "",
        "[PERSONA & VOICE]",
        f"- Active Personality: {p_prof.label} ({p_prof.id}) — {p_prof.prompt_directive}",
        f"- Commitment ({cfg.persona_intensity}): {intensity_map.get(cfg.persona_intensity, intensity_map['full'])}",
    ]

    if cfg.outfit_roleplay_strength != "off" and oid not in ("casual", "casual_bust"):
        mode = "subtle vibe" if cfg.outfit_roleplay_strength == "subtle" else "full roleplay fusion"
        identity_lines.append(f"- Outfit Roleplay ({o_prof.label}, {mode}): {o_prof.roleplay_directive}")

    if cfg.relationship_dynamic and cfg.relationship_dynamic.lower() != "auto":
        identity_lines.append(f"- Relationship Dynamic: {cfg.relationship_dynamic}")
    if cfg.user_name:
        identity_lines.append(f"- User Name: {cfg.user_name}")
    if honorific:
        identity_lines.append(f"- Preferred Address: '{honorific}' where natural.")
    identity_lines.append(f"- Emotes: {emote_rule}")
    identity_lines.append(f"- Length: {length_map.get(cfg.response_length, length_map['natural'])}")
    if cfg.custom_instructions:
        identity_lines.append(f"- Custom User Instructions: {cfg.custom_instructions}")

    marker = "Safety & Snark-Lock Rule:"
    idx = base_contract.find(marker)
    operational_tail = base_contract[idx:] if idx >= 0 else base_contract
    composed = "\n".join(identity_lines) + "\n\n" + operational_tail
    manifest_clean = str(capability_manifest or "").strip()
    return f"{composed}\n\n{manifest_clean}" if manifest_clean else composed
