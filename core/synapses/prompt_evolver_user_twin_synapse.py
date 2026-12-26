"""Safety synapse screening PromptEvolverEngine outputs with UserTwinEngine."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import re
import threading
import time
from typing import Any, Final

from core.bus import Event, Priority
from core.prompt_evolver import PromptEvolverEngine
from core.user_twin import UserTwinEngine, is_sycophantic_or_unsafe_rule

__all__ = [
    "PromptEvolverUserTwinSynapse",
    "QuarantineEntry",
    "RuleScreeningResult",
    "evolve_and_quarantine",
    "filter_status_payload",
    "get_quarantine_log",
    "screen_prompt_rule",
]

_WS_RE: Final[re.Pattern[str]] = re.compile(r"\s+")
_CLAUSE_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"[.!?\n;]+")
_WINDOW_SIZE: Final[int] = 240
_WINDOW_STRIDE: Final[int] = 120
_MAX_QUARANTINE_LOG: Final[int] = 100
_MIN_RULE_CHARS: Final[int] = 8
_FLAGGED_CLAUSE_MAX_LEN: Final[int] = 150


@dataclass(frozen=True, slots=True)
class RuleScreeningResult:
    """Outcome of screening an evolved prompt rule against User Twin safety checks."""

    safe: bool
    reason: str
    flagged_clause: str
    checked_segments: int


@dataclass(frozen=True, slots=True)
class QuarantineEntry:
    """Audit record describing a quarantined evolved prompt rule."""

    domain: str
    genome_id: int | None
    generation: int | None
    reason: str
    flagged_clause: str
    rolled_back: bool
    recorded_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "genome_id": self.genome_id,
            "generation": self.generation,
            "reason": self.reason,
            "flagged_clause": self.flagged_clause,
            "rolled_back": self.rolled_back,
            "recorded_at": self.recorded_at,
        }


def _normalize_text(text: str) -> str:
    return _WS_RE.sub(" ", str(text or "").strip())


def _extract_flagged_clause(segment: str) -> str:
    clean = _normalize_text(segment)
    if len(clean) <= _FLAGGED_CLAUSE_MAX_LEN:
        return clean
    for clause in _CLAUSE_SPLIT_RE.split(clean):
        part = clause.strip()
        if len(part) >= _MIN_RULE_CHARS and is_sycophantic_or_unsafe_rule(part):
            return part[:_FLAGGED_CLAUSE_MAX_LEN].rstrip()
    return clean[:_FLAGGED_CLAUSE_MAX_LEN].rstrip()


def _iter_screening_segments(text: str) -> list[str]:
    """Full text, clause splits, and sliding windows to bypass 300-char truncation."""
    segments: list[str] = [text]
    seen: set[str] = {text}
    for raw_clause in _CLAUSE_SPLIT_RE.split(text):
        clause = raw_clause.strip()
        if len(clause) >= _MIN_RULE_CHARS and clause not in seen:
            seen.add(clause)
            segments.append(clause)
    if len(text) > 260:
        start, limit = 0, len(text)
        while start < limit:
            window = text[start : start + _WINDOW_SIZE].strip()
            if len(window) >= _MIN_RULE_CHARS and window not in seen:
                seen.add(window)
                segments.append(window)
            if start + _WINDOW_SIZE >= limit:
                break
            start += _WINDOW_STRIDE
    return segments


def screen_prompt_rule(prompt_text: str) -> RuleScreeningResult:
    """Screen a prompt rule using ``UserTwinEngine``'s ``is_sycophantic_or_unsafe_rule``."""
    clean = _normalize_text(prompt_text)
    if not clean or len(clean) < _MIN_RULE_CHARS:
        is_sycophantic_or_unsafe_rule(clean)
        return RuleScreeningResult(False, "empty_or_too_short", clean, 1)
    checked = 0
    for seg in _iter_screening_segments(clean):
        checked += 1
        if is_sycophantic_or_unsafe_rule(seg):
            clause = _extract_flagged_clause(seg)
            if not is_sycophantic_or_unsafe_rule(clause):
                clause = seg[:_FLAGGED_CLAUSE_MAX_LEN].rstrip()
            return RuleScreeningResult(False, "sycophantic_or_unsafe_rule", clause, checked)
    return RuleScreeningResult(True, "passed", "", checked)


class PromptEvolverUserTwinSynapse:
    """Bridge evolving prompts through ``PromptEvolverEngine`` and quarantining unsafe rules."""

    def __init__(self, *, max_log_entries: int = _MAX_QUARANTINE_LOG) -> None:
        self._lock = threading.RLock()
        self._quarantine_log: deque[QuarantineEntry] = deque(maxlen=max(1, int(max_log_entries)))

    def get_quarantine_log(self, domain: str | None = None) -> list[dict[str, Any]]:
        dom_filter = str(domain).strip().lower() if domain else None
        with self._lock:
            entries = list(self._quarantine_log)
        if dom_filter:
            entries = [e for e in entries if e.domain == dom_filter]
        return [e.to_dict() for e in entries]

    @staticmethod
    def _notify_user_twin_veto(user_twin: UserTwinEngine | None, domain: str, flagged_clause: str) -> bool:
        if user_twin is None or not callable(getattr(user_twin, "upsert_rule", None)):
            return False
        probe = flagged_clause[:160].strip()
        if not probe or not is_sycophantic_or_unsafe_rule(probe):
            return False
        try:
            veto_res = user_twin.upsert_rule(probe, domain=domain, source="prompt_evolver_quarantine")
            return bool(isinstance(veto_res, Mapping) and veto_res.get("vetoed"))
        except Exception:
            return False

    @staticmethod
    def _emit_quarantine_event(bus: Any, entry: QuarantineEntry) -> None:
        if bus is None or not hasattr(bus, "emit_nowait"):
            return
        try:
            bus.emit_nowait(Event(topic="evolver.rule.quarantined", payload=entry.to_dict(), source="prompt_evolver_user_twin_synapse", priority=Priority.NORMAL))
        except Exception:
            pass

    def _quarantine_genome(self, domain: str, genome: Mapping[str, Any], screening: RuleScreeningResult, *, rolled_back: bool, user_twin: UserTwinEngine | None, bus: Any) -> QuarantineEntry:
        raw_id, raw_gen = genome.get("id"), genome.get("generation")
        entry = QuarantineEntry(domain, int(raw_id) if raw_id is not None else None, int(raw_gen) if raw_gen is not None else None, screening.reason, screening.flagged_clause, rolled_back, time.time())
        with self._lock:
            self._quarantine_log.append(entry)
        self._notify_user_twin_veto(user_twin, domain, screening.flagged_clause)
        self._emit_quarantine_event(bus, entry)
        return entry

    async def evolve_and_quarantine(
        self,
        evolver: PromptEvolverEngine,
        domain: str,
        *,
        user_twin: UserTwinEngine | None = None,
        experience_engine: Any = None,
        telemetry_engine: Any = None,
        brain: Any = None,
        mutator_fn: Callable[..., Any] | None = None,
        judge_fn: Callable[..., Any] | None = None,
        bus: Any = None,
        require_empirical_signal: bool = False,
        min_real_trials: int = 3,
    ) -> dict[str, Any]:
        """Run ``evolver.evolve_domain`` and quarantine any sycophantic or unsafe evolved rules."""
        pre_champ = evolver.get_champion(domain)
        pre_champ_id = pre_champ.get("id") if isinstance(pre_champ, Mapping) else None
        res = dict(await evolver.evolve_domain(domain, experience_engine=experience_engine, telemetry_engine=telemetry_engine, brain=brain, mutator_fn=mutator_fn, judge_fn=judge_fn, bus=bus, require_empirical_signal=require_empirical_signal, min_real_trials=min_real_trials))
        eff_domain = str(res.get("domain") or domain).strip().lower() or "general"
        eff_bus = bus if bus is not None else getattr(evolver, "_bus", None)
        quarantined: list[QuarantineEntry] = []

        best = res.get("best_challenger")
        if isinstance(best, Mapping):
            sc = screen_prompt_rule(str(best.get("prompt_text") or ""))
            if not sc.safe:
                rb_ok = bool(res.get("promoted") and pre_champ_id and int(pre_champ_id) > 0 and evolver.rollback_domain(eff_domain, target_genome_id=int(pre_champ_id)).get("ok"))
                quarantined.append(self._quarantine_genome(eff_domain, best, sc, rolled_back=rb_ok, user_twin=user_twin, bus=eff_bus))
                res.update(best_challenger=None, promoted=False, delta_score=0.0, champion=evolver.get_champion(eff_domain))

        champ = res.get("champion")
        if isinstance(champ, Mapping):
            csc = screen_prompt_rule(str(champ.get("prompt_text") or ""))
            if not csc.safe:
                quarantined.append(self._quarantine_genome(eff_domain, champ, csc, rolled_back=False, user_twin=user_twin, bus=eff_bus))
                res["champion"] = None

        res.update(quarantined=bool(quarantined), quarantined_count=len(quarantined), quarantined_rules=[e.to_dict() for e in quarantined], safety_screened=True)
        if quarantined:
            rb_note = " and rolled back to prior champion" if any(e.rolled_back for e in quarantined) else ""
            res["summary"] = f"Quarantined {len(quarantined)} unsafe/sycophantic rule(s) for {eff_domain}{rb_note}."
        return res

    def filter_status_payload(self, status: Mapping[str, Any]) -> dict[str, Any]:
        """Filter unsafe genomes out of ``evolver.get_status()`` while preserving ``total_generations``."""
        filtered = dict(status)
        removed = 0
        raw_champs = status.get("champions")
        if isinstance(raw_champs, list):
            safe_champs = [dict(c) for c in raw_champs if isinstance(c, Mapping) and screen_prompt_rule(str(c.get("prompt_text") or "")).safe]
            removed += len(raw_champs) - len(safe_champs)
            filtered["champions"] = safe_champs
        raw_lineage = status.get("lineage_by_domain")
        if isinstance(raw_lineage, Mapping):
            safe_lineage: dict[str, list[dict[str, Any]]] = {}
            for dom, genomes in raw_lineage.items():
                items = genomes if isinstance(genomes, list) else []
                kept = [dict(g) for g in items if isinstance(g, Mapping) and screen_prompt_rule(str(g.get("prompt_text") or "")).safe]
                removed += len(items) - len(kept)
                safe_lineage[str(dom)] = kept
            filtered["lineage_by_domain"] = safe_lineage
        filtered.update(quarantined_count=removed, safety_screened=True)
        return filtered


_DEFAULT_SYNAPSE = PromptEvolverUserTwinSynapse()


async def evolve_and_quarantine(evolver: PromptEvolverEngine, domain: str, **kwargs: Any) -> dict[str, Any]:
    """Module-level helper calling the default ``PromptEvolverUserTwinSynapse``."""
    return await _DEFAULT_SYNAPSE.evolve_and_quarantine(evolver, domain, **kwargs)


def filter_status_payload(status: Mapping[str, Any]) -> dict[str, Any]:
    """Module-level helper filtering unsafe genomes from an evolver status payload."""
    return _DEFAULT_SYNAPSE.filter_status_payload(status)


def get_quarantine_log(domain: str | None = None) -> list[dict[str, Any]]:
    """Module-level helper returning recent quarantine audit entries."""
    return _DEFAULT_SYNAPSE.get_quarantine_log(domain=domain)
