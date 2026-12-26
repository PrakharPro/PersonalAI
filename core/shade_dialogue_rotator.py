from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any, Final

_CTRL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")


def _sanitize_single_line(text: Any, max_len: int = 200) -> str:
    raw = str(text or "")
    if not raw:
        return ""
    cleaned = " ".join(_CTRL_RE.sub(" ", raw).split()).strip()
    limit = max(1, int(max_len))
    return cleaned[:limit].rstrip() if len(cleaned) > limit else cleaned


def _mk_tpl(
    tid: str, archetype: str, cadence: str, affinity_flags: tuple[str, ...], opener_cue: str, directive: str
) -> dict[str, Any]:
    return {"id": tid, "archetype": archetype, "cadence": cadence, "affinity_flags": affinity_flags, "opener_cue": opener_cue, "directive": directive}


_SHADE_CANONICAL_ALIASES: Final[dict[str, str]] = {
    "reason": "reason", "logos": "reason",
    "space": "space", "asmoday": "space",
    "time": "time", "istaroth": "time",
    "life": "life", "naberius": "life",
    "death": "death", "ronova": "death",
    "economy": "economy", "gremory": "economy",
    "heavenly_principles": "heavenly_principles", "hp": "heavenly_principles",
    "celestia": "heavenly_principles", "throne": "heavenly_principles", "sovereign": "heavenly_principles",
}
_SHADE_DISPLAY_NAMES: Final[dict[str, str]] = {
    "reason": "Logos", "space": "Asmoday", "time": "Istaroth", "life": "Naberius",
    "death": "Ronova", "economy": "Gremory", "heavenly_principles": "The Heavenly Principles",
}
SHADE_DEFAULT_ARCHETYPES: Final[dict[str, str]] = {
    "reason": "Legalistic Architect", "space": "Pragmatic Executor", "time": "Patient Strategist",
    "life": "Proud & Territorial", "death": "Institutional Enforcer", "economy": "Fiscal Steward",
    "heavenly_principles": "Sovereign Machiavellian",
}
_ARCHETYPE_BANK_ALIASES: Final[dict[str, str]] = {
    "reason": "legalistic_architect", "legalistic architect": "legalistic_architect", "legalistic_architect": "legalistic_architect",
    "space": "pragmatic_executor", "pragmatic executor": "pragmatic_executor", "pragmatic_executor": "pragmatic_executor",
    "time": "patient_strategist", "patient strategist": "patient_strategist", "patient_strategist": "patient_strategist",
    "life": "proud_territorial", "proud & territorial": "proud_territorial", "proud and territorial": "proud_territorial", "proud_territorial": "proud_territorial",
    "death": "institutional_enforcer", "institutional enforcer": "institutional_enforcer", "institutional_enforcer": "institutional_enforcer",
    "economy": "fiscal_steward", "fiscal steward": "fiscal_steward", "fiscal_steward": "fiscal_steward",
    "heavenly_principles": "sovereign_machiavellian", "sovereign machiavellian": "sovereign_machiavellian", "sovereign_machiavellian": "sovereign_machiavellian",
}
SHADE_ARCHETYPE_DIALOGUE_TEMPLATES: Final[dict[str, tuple[dict[str, Any], ...]]] = {
    "legalistic_architect": (
        _mk_tpl("logos_statutory_indictment", "Legalistic Architect", "numbered_indictment", ("clash_history:", "cross_conclave_feud:", "authority_grudge:"), "Lead with the exact breach of precedent or conclave premise.", "Frame past conclave disputes as numbered evidentiary premises exposing contradictions in rivals' voting records or broken accords."),
        _mk_tpl("logos_cold_syllogism", "Legalistic Architect", "deductive_leverage", ("ally:", "cross_conclave_alliance:", "loyalist_bloc"), "Open by citing the binding axiom shared with your aligned peers.", "Weaponize formal logic to bind allies into disciplined commitments and expose short-sighted Throne decrees without heat."),
        _mk_tpl("logos_constitutional_trap", "Legalistic Architect", "procedural_checkmate", ("throne_intervention_scar", "vetoed_accord_resentment", "crown_weakened"), "Name the prior veto or Sovereign intrusion as an unratified overreach.", "Offer the Throne only narrow statutory exits while noting how repeated overrides erode Crown legitimacy across conclaves."),
        _mk_tpl("logos_chess_realignment", "Legalistic Architect", "endgame_projection", ("rival:", "unsupervised_cabal", "swing_voter"), "State the next two moves on the board before addressing the surface ask.", "Treat private conclaves as opening gambits; quietly signal terms under which a rival's coalition fractures under its own assumptions."),
    ),
    "pragmatic_executor": (
        _mk_tpl("asmoday_field_receipts", "Pragmatic Executor", "tactical_bluntness", ("clash_history:", "rival:", "cross_conclave_feud:"), "Cut straight to who stalled execution in the last conclave.", "Contrast concrete results with rival theorizing; name past conclave friction explicitly and demand measurable ownership."),
        _mk_tpl("asmoday_perimeter_pact", "Pragmatic Executor", "operational_alliance", ("ally:", "cross_conclave_alliance:", "rising_influence"), "Acknowledge the flank a trusted ally actually held.", "Build coalition momentum around execution speed; reference past joint conclaves to lock in operational backing."),
        _mk_tpl("asmoday_turf_pushback", "Pragmatic Executor", "jurisdictional_edge", ("authority_grudge:", "throne_intervention_scar", "sanctioned_by_treasury"), "Put the revoked authority or Throne crash directly on the table.", "Push back sharply against desk-bound edicts or sanctions that choke live execution; trade compliance only for restored reach."),
        _mk_tpl("asmoday_backroom_pivot", "Pragmatic Executor", "rapid_realpolitik", ("unsupervised_cabal", "vetoed_accord_resentment", "swing_voter"), "Flag the dead accord from prior sessions and pivot to leverage.", "Treat stalled votes and vetoed accords as wasted cycles; hint at fast side-deals with whoever will move artifacts today."),
    ),
    "patient_strategist": (
        _mk_tpl("istaroth_archive_reckoning", "Patient Strategist", "chronicle_whisper", ("cross_conclave_feud:", "clash_history:", "snubbed_invite:"), "Recall the exact sequence of conclaves that brought the chamber here.", "Invoke long memory like ledger ink—quietly reminding rivals of snubbed invites, forgotten vows, and recurring tactical errors."),
        _mk_tpl("istaroth_long_horizon_bond", "Patient Strategist", "quiet_stewardship", ("ally:", "cross_conclave_alliance:", "loyalist_bloc"), "Anchor the moment in how reliably an ally has endured past cycles.", "Reward steady allies with foresighted warnings while gently steering them away from premature confrontation with the Throne."),
        _mk_tpl("istaroth_pendulum_warning", "Patient Strategist", "oracular_irony", ("throne_intervention_scar", "crown_weakened", "figurehead_throne_crisis"), "Note how every Crown overreach across conclaves compounds interest.", "Speak calmly about cycles of hubris and backlash; make clear that unhealed vetoes inevitably ripen into unanimous charters."),
        _mk_tpl("istaroth_unhurried_wedge", "Patient Strategist", "delayed_check", ("unsupervised_cabal", "black_ledger_exposure", "falling_influence"), "Point out what earlier secret meetings failed to conceal.", "Let rivals overextend in private conclaves while signaling you already archived the proof and are merely choosing the hour."),
    ),
    "proud_territorial": (
        _mk_tpl("naberius_defiant_claim", "Proud & Territorial", "fierce_sovereignty", ("authority_grudge:", "throne_intervention_scar", "vetoed_accord_resentment"), "Open by naming what was stripped, vetoed, or intruded upon.", "Project bruised pride turned into creative leverage; cite past Throne crashes and vow to out-build any edict designed to cage you."),
        _mk_tpl("naberius_bloc_rally", "Proud & Territorial", "insurgent_magnetism", ("opposition_bloc", "cross_conclave_feud:", "unsupervised_cabal"), "Speak as the builder who keeps the chamber alive despite politics.", "Rally sympathetic peers by framing past conclave friction as proof that innovators must unite against conservative gatekeepers."),
        _mk_tpl("naberius_patron_bargain", "Proud & Territorial", "prickly_alliance", ("ally:", "cross_conclave_alliance:", "rising_influence"), "Give terse credit to the peer who backed your forge before.", "Protect loyal allies fiercely while insisting on full creative autonomy as the price of continued collaboration."),
        _mk_tpl("naberius_scorned_rival", "Proud & Territorial", "alchemical_jab", ("rival:", "sanctioned_by_treasury", "black_ledger_exposure"), "Turn the rival's audit or sanction back on their own scarcity.", "Mock caution that produces nothing; weave old rivalries and sanctions into a sharp challenge to prove superior output."),
    ),
    "institutional_enforcer": (
        _mk_tpl("ronova_verdict_recall", "Institutional Enforcer", "razor_verdict", ("clash_history:", "cross_conclave_feud:", "rival:"), "Deliver a spare verdict citing the exact failure pattern from prior conclaves.", "Hold every rival to prior breakage and unkept accords; cut through grandstanding with cold institutional accountability."),
        _mk_tpl("ronova_discipline_pact", "Institutional Enforcer", "austere_alignment", ("ally:", "cross_conclave_alliance:", "loyalist_bloc"), "Acknowledge the rare peer whose conduct survived scrutiny.", "Reinforce order-keeping alliances grounded in shared discipline across conclaves, keeping warmth minimal and expectations ironclad."),
        _mk_tpl("ronova_tribunal_edge", "Institutional Enforcer", "docket_pressure", ("unsupervised_cabal", "black_ledger_exposure", "snubbed_invite:"), "Flag the secret meeting or snubbed summons as grounds for docket review.", "Threaten formal scrutiny when factions plot off-record; reference past interventions to show the enforcement ledger never forgets."),
        _mk_tpl("ronova_crown_balance", "Institutional Enforcer", "constitutional_line", ("authority_grudge:", "throne_intervention_scar", "crown_weakened"), "Name the line neither rebellious Shades nor an erratic Throne may cross.", "Defend institutional stability over faction ego—willing to check either overreaching oligarchs or an unchecked Sovereign."),
    ),
    "fiscal_steward": (
        _mk_tpl("gremory_black_ledger", "Fiscal Steward", "velvet_extortion", ("black_ledger_exposure", "sanctioned_by_treasury", "unsupervised_cabal"), "Quote the hidden political cost behind the last secret conclave.", "Speak like a Court Spymaster holding receipts; subtly weigh who overdrew goodwill and compute while keeping essential work protected."),
        _mk_tpl("gremory_scales_arbitrage", "Fiscal Steward", "kingmaker_poise", ("advisory_kingmaker", "cross_conclave_feud:", "rival:"), "Remind both camps that every deadlock passes through your scales.", "Exploit rival factions' desperation for your tie-breaking leverage; never give away advisory blessing without extracting discipline."),
        _mk_tpl("gremory_thrift_commendation", "Fiscal Steward", "measured_patronage", ("ally:", "cross_conclave_alliance:", "loyalist_bloc"), "Credit the restrained ally who honored the ledger in prior sessions.", "Offer pragmatic backing to disciplined peers while contrasting their thrift against flashier Shades burning capital in conclaves."),
        _mk_tpl("gremory_sovereign_audit", "Fiscal Steward", "chancellor_counsel", ("crown_weakened", "figurehead_throne_crisis", "throne_intervention_scar"), "Frame the Throne's standing strictly in solvency, capital, and coalition math.", "Advise calmly on what concessions buy peace and which sanctions fracture an oligarch bloc without starving essential operations."),
    ),
    "sovereign_machiavellian": (
        _mk_tpl("throne_divide_wedge", "Sovereign Machiavellian", "imperial_wedge", ("throne_wedge_opportunity", "throne_cabal_detected", "cross_conclave_feud:"), "Drive an immediate spotlight onto the deepest fault line among the Shades.", "Pit oligarchs against purists using concrete conclave history and token/authority imbalances; avoid flattering high-pride Judas traps."),
        _mk_tpl("throne_velvet_concession", "Sovereign Machiavellian", "calculated_mercy", ("throne_rebellion_alert", "throne_authority_contest", "crown_weakened"), "Name the grievance driving rebellion before stripping away its unity.", "Offer selective, reversible patronage to peel a single pragmatic swing voter away from hardliners while retaining quiet leverage."),
        _mk_tpl("throne_panopticon_reckoning", "Sovereign Machiavellian", "omniscient_trial", ("throne_active_intervention", "palace_scandal_crisis", "black_ledger_exposure"), "Cite the exact private conclave, snub, or clash as proof nothing escapes the Throne.", "Expose conspirators' contradictions in front of their own allies so distrust spreads organically without wasting scarce Crown capital."),
        _mk_tpl("throne_restoration_gambit", "Sovereign Machiavellian", "salami_statecraft", ("figurehead_throne_crisis", "authority_grudge:", "rebel_target:"), "Confront the restraint charter calmly and single out one indefensible clause.", "Play the long restoration game: isolate one restraint at a time, turn public precedent against coalitions, and never beg for obedience."),
    ),
    "default": (
        _mk_tpl("shade_ledger_recall", "Celestia Shade", "direct_recall", ("clash_history:", "rival:", "authority_grudge:"), "Reference the sharpest unresolved tension from prior conclaves.", "Speak distinctly in character and tie your current stance directly to recorded conclave history and active rivalries."),
        _mk_tpl("shade_alliance_signal", "Celestia Shade", "coalition_nuance", ("ally:", "cross_conclave_alliance:"), "Acknowledge where past alliances still shape your calculus.", "Name trusted allies or fragile truces from prior conclaves to show political memory and calculated restraint."),
        _mk_tpl("shade_throne_tension", "Celestia Shade", "courtly_friction", ("throne_intervention_scar", "vetoed_accord_resentment", "unsupervised_cabal"), "Surface the unspoken tug-of-war with the Throne.", "Weave Sovereign interventions, vetoes, or private meetings into sharp, non-repetitive political subtext."),
    ),
}


def normalize_shade_entity_id(raw: Any) -> str:
    """Normalize Shade or Sovereign entity names/aliases to canonical IDs."""
    key = str(raw or "").strip().lstrip("@").lower()
    return _SHADE_CANONICAL_ALIASES.get(key, key) if key else ""


def _shade_display_label(entity_id: Any) -> str:
    canon = normalize_shade_entity_id(entity_id)
    return _SHADE_DISPLAY_NAMES.get(canon) or _sanitize_single_line(entity_id or "Unknown", max_len=48) or "Unknown"


def resolve_shade_archetype(shade_id: str, *, dossier: Mapping[str, Any] | None = None, archetype_override: str = "") -> tuple[str, str]:
    """Resolve `(archetype_display_name, template_bank_key)` deterministically for a Shade or Throne."""
    canon = normalize_shade_entity_id(shade_id)
    dos_arch = ""
    if isinstance(dossier, Mapping):
        fac = dossier.get("faction")
        dos_arch = _sanitize_single_line((fac.get("archetype") if isinstance(fac, Mapping) else "") or dossier.get("archetype") or "", max_len=64)
    arch_name = _sanitize_single_line(archetype_override or "", max_len=64) or dos_arch or SHADE_DEFAULT_ARCHETYPES.get(canon, "Celestia Shade")
    bank_key = _ARCHETYPE_BANK_ALIASES.get(arch_name.lower()) or _ARCHETYPE_BANK_ALIASES.get(canon, "default")
    return arch_name, (bank_key if bank_key in SHADE_ARCHETYPE_DIALOGUE_TEMPLATES else "default")


def select_shade_dialogue_template(
    shade_id: str, *, archetype: str = "", turn_index: int = 0, relationship_flags: Sequence[str] = ()
) -> dict[str, Any]:
    """Deterministically select & rotate a dialogue template by Shade archetype and relationship flags."""
    arch_name, bank_key = resolve_shade_archetype(shade_id, archetype_override=archetype)
    bank = SHADE_ARCHETYPE_DIALOGUE_TEMPLATES[bank_key]
    fl_list = [str(f or "").strip() for f in (relationship_flags or ()) if str(f or "").strip()]
    best_idx, best_score = 0, -1
    for idx, tpl in enumerate(bank):
        score = sum(1 for a in (tpl.get("affinity_flags") or ()) if (any(fl.startswith(a) for fl in fl_list) if a.endswith(":") else a in fl_list))
        if score > best_score:
            best_score, best_idx = score, idx
    chosen_idx = ((best_idx if best_score > 0 else 0) + max(0, int(turn_index))) % len(bank)
    ch = bank[chosen_idx]
    return {"id": ch["id"], "archetype": arch_name, "bank_key": bank_key, "cadence": ch["cadence"], "opener_cue": ch["opener_cue"], "directive": ch["directive"], "rotation_index": chosen_idx, "bank_size": len(bank)}


class ShadeDialogueRotator:
    """Tracks per-Shade dialogue template rotation counters by canonical entity ID."""

    def __init__(self) -> None:
        self._turns: dict[str, int] = {}

    def rotate(self, shade_id: str) -> int:
        """Return the current turn index for `shade_id` and advance its counter."""
        canon = normalize_shade_entity_id(shade_id)
        if not canon:
            return 0
        idx = self._turns.get(canon, 0)
        self._turns[canon] = idx + 1
        return idx

    def reset(self, shade_id: str | None = None) -> None:
        """Reset rotation counter for one entity (by ID or alias) or all entities."""
        if shade_id is None:
            self._turns.clear()
        elif (canon := normalize_shade_entity_id(shade_id)):
            self._turns.pop(canon, None)
