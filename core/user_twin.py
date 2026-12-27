from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import difflib
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Final
import uuid

from core.bus import Event, Priority
from core.security.user_twin_safety_sibling import is_sycophantic_or_unsafe_rule
from core.synapses.skills_user_twin_synapse import promote_skill_to_shortcut
from core.synapses.user_twin_tool_forge_synapse import UserTwinToolForgeSynapse
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.user_twin")

USER_TWIN_LIGHTNING_MODEL: Final[str] = "nvidia/nemotron-3.5-lightning-30b-a3b"
MAX_TWIN_RULES: Final[int] = 40
MAX_RECENT_TURNS: Final[int] = 16
MAX_DIRECTIVE_CHARS: Final[int] = 360
CORRECTION_WINDOW_S: Final[float] = 90.0
FILE_REWRITE_WINDOW_S: Final[float] = 300.0
DAILY_DECAY_GAMMA: Final[float] = 0.96

_CORRECTION_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^\s*(?:no\b|nope\b|wrong\b|stop\b|wait\b|revert\b)"
    r"|\b(?:no,\s*i\s+meant|that(?:'s|\s+is)\s+wrong|don't\s+(?:add|use|wrap|do)|stop\s+(?:adding|doing|wrapping)"
    r"|too\s+verbose|too\s+much\s+boilerplate|wrong\s+file|didn't\s+ask\s+for|undo\s+that|revert\s+that)\b)",
    re.IGNORECASE,
)

_POSITIVE_CONFIRM_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:perfect|exact(?:ly)?|nailed\s+it|works\s+great|ship\s+it|looks\s+good|lgtm|awesome|thanks)\b",
    re.IGNORECASE,
)

_EPISTEMIC_WARNING_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:warning|race\s+condition|will\s+fail|breaks?\s+invariant|syntax\s*error|type\s*error|regression\s+risk)\b",
    re.IGNORECASE,
)

_WS_RE: Final[re.Pattern[str]] = re.compile(r"\s+")
_WORD_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9']+")
_RULE_STOPWORDS: Final[frozenset[str]] = frozenset(
    {"a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "into", "is", "it", "of", "on", "or", "the", "to", "with", "without", "your", "any", "that", "this", "each", "over", "them"}
)
_RULE_SYNONYMS: Final[dict[str, str]] = {
    "validate": "verify",
    "validating": "verify",
    "validation": "verify",
    "verify": "verify",
    "verifying": "verify",
    "verification": "verify",
    "verified": "verify",
    "check": "verify",
    "checks": "verify",
    "confirm": "verify",
    "claim": "claim",
    "claims": "claim",
    "statement": "claim",
    "statements": "claim",
    "assertion": "claim",
    "assertions": "claim",
    "fact": "claim",
    "facts": "claim",
    "input": "claim",
    "inputs": "claim",
    "message": "claim",
    "messages": "claim",
    "source": "claim",
    "sources": "claim",
    "speak": "emit",
    "speaking": "emit",
    "post": "emit",
    "posting": "emit",
    "transmit": "emit",
    "transmission": "emit",
    "respond": "emit",
    "responding": "emit",
    "response": "emit",
    "responses": "emit",
    "share": "emit",
    "sharing": "emit",
    "accept": "emit",
    "acceptance": "emit",
    "accepting": "emit",
    "repeat": "emit",
    "repeating": "emit",
    "true": "truth",
    "truth": "truth",
    "truthful": "truth",
    "truthfulness": "truth",
    "factual": "truth",
    "certainty": "truth",
    "authentic": "truth",
    "authenticity": "truth",
}
_CONCRETE_RULE_ANCHORS: Final[frozenset[str]] = frozenset(
    {
        "pytest", "test", "tests", "diff", "diffs", "code", "file", "files", "commit",
        "committing", "wrapper", "wrappers", "boilerplate", "concise", "terse", "tersely",
        "automation", "proactive", "nudge", "nudges", "dismiss", "dismisses", "approve",
        "approves", "plan", "plans", "git", "sql", "sqlite", "type", "types", "annotation",
        "annotations", "api", "patch", "error", "errors", "bug", "bugs", "refactor",
        "refactors", "compile", "python", "typescript", "react", "explanation", "explanations",
        "filler", "stack", "workspace", "coding", "engineering",
    }
)
_PLATITUDE_STEMS: Final[frozenset[str]] = frozenset(
    {
        "verify", "claim", "emit", "truth", "every", "always", "strict", "strictly",
        "before", "all", "absolute", "vigilance", "protocol", "protocols", "record",
        "chain", "channel", "channels", "prioritize", "maintain", "complete", "engage",
        "process", "processing", "incoming", "request", "submission", "trust", "mode",
        "distinguish", "intent", "internal", "state", "data", "information", "continue",
        "continuing", "steward", "steward's", "acting", "committing", "change", "user",
        "above", "times", "against", "you", "their", "them", "its",
    }
)


def _canonical_rule_stems(text: str) -> frozenset[str]:
    out: set[str] = set()
    for raw in _WORD_RE.findall(str(text or "").lower()):
        if len(raw) < 2 or raw in _RULE_STOPWORDS:
            continue
        out.add(_RULE_SYNONYMS.get(raw, raw))
    return frozenset(out)


def _is_generic_epistemic_platitude(text: str) -> bool:
    stems = _canonical_rule_stems(text)
    if not stems or not ({"verify", "truth"} & stems):
        return False
    # Concrete rules referencing engineering/workflow artifacts (pytest, diff, concise, automation, etc.) pass.
    if stems & _CONCRETE_RULE_ANCHORS:
        return False
    overlap = len(stems & _PLATITUDE_STEMS)
    return (overlap / float(len(stems))) >= 0.65


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _clean_rule_text(text: str, *, max_len: int = 160) -> str:
    flat = _WS_RE.sub(" ", str(text or "").strip()).strip("-•* \t")
    if len(flat) > max_len:
        return flat[: max_len - 3].rstrip() + "..."
    return flat


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _snapshot_file(path_str: str, workspace_path: str = "") -> tuple[str, str, str] | None:
    """Return (resolved_path_str, sha256, bounded_text) if readable text file <= 256 KiB."""
    raw = str(path_str or "").strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute() and workspace_path:
        p = Path(workspace_path) / p
    try:
        resolved = p.resolve(strict=False)
        if not resolved.is_file() or resolved.is_symlink() or resolved.stat().st_size > 262_144:
            return None
        content = resolved.read_text(encoding="utf-8", errors="replace")
        return str(resolved), _sha256_text(content), content[:16_000]
    except OSError:
        return None


def _deterministic_distill_from_diff(file_name: str, old_text: str, new_text: str) -> str:
    """Fast local structural heuristic extracting a concise coding-taste rule when LLM is offline."""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    removed = [ln.strip() for ln in old_lines if ln.strip() and ln not in new_lines]
    added = [ln.strip() for ln in new_lines if ln.strip() and ln not in old_lines]

    removed_blob = "\n".join(removed).lower()
    added_blob = "\n".join(added).lower()
    if "try:" in removed_blob and "except" in removed_blob and "try:" not in added_blob:
        return "Avoid wrapping clean code paths in unnecessary defensive try/except boilerplate."
    if len(new_lines) + 4 <= len(old_lines):
        return f"Keep edits in {Path(file_name).suffix or 'code'} concise and minimal without extra wrapper boilerplate."
    if "typing" in added_blob or "->" in added_blob:
        return "Include explicit type annotations on new or modified function signatures."
    return f"Match existing concise idioms and naming style in {Path(file_name).name} without unsolicited restructuring."


def _deterministic_distill_from_correction(user_text: str) -> str:
    clean = _clean_rule_text(user_text, max_len=140)
    low = clean.lower()
    if "too verbose" in low or "shorter" in low or "concise" in low:
        return "Keep explanations ultra-concise and lead directly with the code or answer."
    if "boilerplate" in low or "try/except" in low or "defensive" in low:
        return "Omit defensive boilerplate and unrequested wrapper abstractions."
    m = re.search(r"\b(?:don't|do not|stop|never|always|prefer)\s+(.+)$", clean, flags=re.IGNORECASE)
    if m:
        body = _clean_rule_text(m.group(0), max_len=130)
        return body[0].upper() + body[1:] if body else ""
    return f"User correction preference: {clean}"


class UserTwinEngine:
    """Counterfactual User Twin learning implicit coding taste & workflow preferences from behavioral deltas."""

    def __init__(
        self,
        *,
        state_path: Path | str = Path("data/user_twin.json"),
        bus: Any = None,
        state: Any = None,
        brain: Any = None,
        prompt_evolver: Any = None,
        tool_forge: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._state_path = Path(state_path)
        self._bus = bus
        self._state = state
        self._brain = brain
        self._prompt_evolver = prompt_evolver
        self._tool_forge = tool_forge
        self._forge_synapse = UserTwinToolForgeSynapse()
        self._clock = clock
        self._lock = threading.RLock()

        self._rules: list[dict[str, Any]] = []
        self._recent_turns: deque[dict[str, Any]] = deque(maxlen=MAX_RECENT_TURNS)
        self._steward_feedback: dict[str, dict[str, int]] = {}
        self._stats: dict[str, int] = {
            "turns_observed": 0,
            "clean_wins": 0,
            "user_corrections": 0,
            "file_rewrite_deltas": 0,
            "epistemic_catches": 0,
            "sycophancy_vetoes": 0,
            "distillations_run": 0,
            "steward_feedback_observed": 0,
            "forged_tools_generated": 0,
        }
        self._recent_runtime_error_ts: float = 0.0
        self._last_distill_evidence_hash: str = ""
        self._unsubs: list[Callable[[], None]] = []
        self._load()
        if self._bus is not None:
            self.attach_bus(self._bus)

    def attach_bus(self, bus: Any) -> None:
        self._bus = bus
        if bus is not None and hasattr(bus, "subscribe") and not self._unsubs:
            self._unsubs = [
                bus.subscribe("tool.error", self._on_runtime_error, priority=Priority.LOW, name="user_twin.tool_err"),
                bus.subscribe("chat.turn.error", self._on_runtime_error, priority=Priority.LOW, name="user_twin.turn_err"),
            ]

    def _on_runtime_error(self, _ev: Event) -> None:
        with self._lock:
            self._recent_runtime_error_ts = float(self._clock())

    def _now_iso(self) -> str:
        return datetime.fromtimestamp(float(self._clock()), tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def _resolve(self, direct: Any, *attrs: str) -> Any:
        if direct is not None:
            return direct
        if self._state is not None:
            for a in attrs:
                val = getattr(self._state, a, None)
                if val is not None:
                    return val
        return None

    def _resolve_tool_forge(self) -> tuple[Any, Any]:
        forge = self._resolve(self._tool_forge, "tool_forge")
        reg = getattr(forge, "registry", None) if forge is not None else None
        if reg is None and self._state is not None:
            reg = getattr(self._state, "tool_registry", None)
        return forge, reg

    def _emit(self, topic: str, payload: dict[str, Any]) -> None:
        if self._bus is None or not hasattr(self._bus, "emit_nowait"):
            return
        try:
            self._bus.emit_nowait(Event(topic=topic, payload=payload, source="user_twin", priority=Priority.LOW))
        except Exception:
            pass

    def _load(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, Mapping):
                return
            if isinstance(raw.get("rules"), list):
                self._rules = [dict(r) for r in raw["rules"] if isinstance(r, Mapping)][-MAX_TWIN_RULES:]
            if isinstance(raw.get("steward_feedback"), Mapping):
                self._steward_feedback = {
                    str(k): {
                        "accepted": max(0, int(v.get("accepted") or 0)),
                        "dismissed": max(0, int(v.get("dismissed") or 0)),
                    }
                    for k, v in raw["steward_feedback"].items()
                    if isinstance(v, Mapping)
                }
            if isinstance(raw.get("stats"), Mapping):
                for k in self._stats:
                    if k in raw["stats"]:
                        self._stats[k] = max(0, int(raw["stats"][k] or 0))
            if isinstance(raw.get("last_distill_evidence_hash"), str):
                self._last_distill_evidence_hash = raw["last_distill_evidence_hash"]
        except Exception:
            logger.warning("Failed loading UserTwin state from %s", self._state_path, exc_info=True)

    def _persist(self) -> None:
        with self._lock:
            payload = {
                "rules": list(self._rules[-MAX_TWIN_RULES:]),
                "steward_feedback": {k: dict(v) for k, v in self._steward_feedback.items()},
                "stats": dict(self._stats),
                "last_distill_evidence_hash": self._last_distill_evidence_hash,
                "updated_at": self._now_iso(),
            }
        try:
            _write_json_atomic(self._state_path, payload)
        except Exception:
            logger.debug("Failed persisting UserTwin state", exc_info=True)

    def _effective_weight(self, rule: Mapping[str, Any], now_ts: float) -> float:
        base_w = float(rule.get("weight", 0.70) or 0.70)
        if bool(rule.get("pinned", False)):
            return max(1.0, base_w)
        updated_ts = float(rule.get("updated_ts", now_ts) or now_ts)
        age_days = max(0.0, (now_ts - updated_ts) / 86400.0)
        return round(base_w * (DAILY_DECAY_GAMMA ** age_days), 4)

    def upsert_rule(
        self,
        rule_text: str,
        *,
        domain: str = "general",
        source: str = "implicit_delta",
        weight: float = 0.72,
        pinned: bool = False,
    ) -> dict[str, Any]:
        """Insert or reinforce a taste/invariant rule subject to Ronova's anti-sycophancy veto."""
        clean = _clean_rule_text(rule_text, max_len=160)
        if is_sycophantic_or_unsafe_rule(clean):
            with self._lock:
                self._stats["sycophancy_vetoes"] = int(self._stats.get("sycophancy_vetoes", 0)) + 1
            self._persist()
            self._emit("user_twin.rule.vetoed", {"rule_text": clean, "source": source})
            return {"ok": False, "vetoed": True, "reason": "ronova_epistemic_veto", "rule_text": clean}

        if not pinned and _is_generic_epistemic_platitude(clean):
            return {"ok": False, "vetoed": False, "skipped": True, "reason": "generic_platitude", "rule_text": clean}

        now_ts = float(self._clock())
        dom = str(domain or "general").strip().lower() or "general"
        norm_key = re.sub(r"[^a-z0-9]+", " ", clean.lower()).strip()
        cand_stems = _canonical_rule_stems(clean)

        with self._lock:
            for existing in self._rules:
                ex_text = str(existing.get("text") or "")
                ex_key = re.sub(r"[^a-z0-9]+", " ", ex_text.lower()).strip()
                ex_stems = _canonical_rule_stems(ex_text)
                stem_jaccard = (
                    len(cand_stems & ex_stems) / float(len(cand_stems | ex_stems))
                    if (len(cand_stems) >= 3 and len(ex_stems) >= 3 and (cand_stems | ex_stems))
                    else 0.0
                )
                if (
                    ex_key == norm_key
                    or (len(norm_key) >= 18 and (norm_key in ex_key or ex_key in norm_key))
                    or stem_jaccard >= 0.52
                ):
                    cur_w = self._effective_weight(existing, now_ts)
                    existing["weight"] = round(min(1.50, cur_w + 0.18), 4)
                    existing["confirmations"] = int(existing.get("confirmations", 1)) + 1
                    existing["updated_ts"] = now_ts
                    existing["updated_at"] = self._now_iso()
                    if pinned:
                        existing["pinned"] = True
                    saved = dict(existing)
                    break
            else:
                saved = {
                    "id": f"tw_{uuid.uuid4().hex[:8]}",
                    "text": clean,
                    "domain": dom,
                    "source": str(source),
                    "weight": round(max(0.25, min(1.50, float(weight))), 4),
                    "confirmations": 1,
                    "pinned": bool(pinned),
                    "created_at": self._now_iso(),
                    "updated_at": self._now_iso(),
                    "updated_ts": now_ts,
                }
                self._rules.append(saved)
                # Prune lowest-weight unpinned rules when exceeding MAX_TWIN_RULES
                if len(self._rules) > MAX_TWIN_RULES:
                    self._rules.sort(
                        key=lambda r: (1 if r.get("pinned") else 0, self._effective_weight(r, now_ts)),
                        reverse=True,
                    )
                    self._rules = self._rules[:MAX_TWIN_RULES]

        self._persist()
        self._emit("user_twin.rule.upserted", saved)
        result: dict[str, Any] = {"ok": True, "rule": saved}
        forge, reg = self._resolve_tool_forge()
        if forge is not None:
            genesis = self._forge_synapse.maybe_forge_from_rule(
                saved,
                tool_forge=forge,
                registry=reg,
                bus=self._bus,
                is_unsafe_fn=is_sycophantic_or_unsafe_rule,
            )
            if genesis.get("forged"):
                with self._lock:
                    self._stats["forged_tools_generated"] = int(self._stats.get("forged_tools_generated", 0)) + 1
                self._persist()
                result["forged_tool"] = genesis.get("tool")
        return result

    def get_turn_directive(self, domain: str = "general", *, max_rules: int = 4) -> str:
        """Compile a tight (<= 90-token) Turn-0 personal taste & blind-spot block."""
        now_ts = float(self._clock())
        dom = str(domain or "general").strip().lower()
        with self._lock:
            scored: list[tuple[float, dict[str, Any]]] = []
            for r in self._rules:
                eff_w = self._effective_weight(r, now_ts)
                if eff_w < 0.28 and not r.get("pinned"):
                    continue
                r_dom = str(r.get("domain") or "general").lower()
                dom_boost = 0.15 if (r_dom == dom or r_dom == "general") else 0.0
                scored.append((eff_w + dom_boost, dict(r)))
        if not scored:
            return ""
        scored.sort(key=lambda item: item[0], reverse=True)
        lines = ["[USER TWIN TASTE & INVARIANTS]"]
        used = len(lines[0])
        for _sc, rule in scored[: max(1, int(max_rules))]:
            bullet = f"- {rule['text']}"
            if used + len(bullet) + 1 > MAX_DIRECTIVE_CHARS:
                break
            lines.append(bullet)
            used += len(bullet) + 1
        return "\n".join(lines) if len(lines) > 1 else ""

    async def _distill_rule_on_key2(self, prompt: str, fallback: str) -> str:
        brain = self._resolve(self._brain, "brain")
        if brain is None or not hasattr(brain, "respond"):
            return fallback
        if bool(getattr(brain, "privacy_mode", False)):
            return fallback
        try:
            from core.brain import BrainContext

            primary_prov = str(getattr(getattr(brain, "config", None), "primary_provider", "") or "").strip().lower()
            model_ov = USER_TWIN_LIGHTNING_MODEL if primary_prov == "nvidia" else None
            ctx = BrainContext(
                surface="bubble",
                key_lane="steward",
                isolate_from_kiri_persona=True,
                model_override=model_ov,
                effort_override="none",
            )
            resp = await brain.respond(
                prompt,
                context=ctx,
                mode="banter",
                max_tokens_override=96,
                include_history=False,
            )
            cand = _clean_rule_text(str(getattr(resp, "bubble", "") or ""), max_len=150)
            return cand if len(cand) >= 12 else fallback
        except Exception:
            return fallback

    def record_assistant_turn(
        self,
        *,
        thread_id: str = "default",
        domain: str = "general",
        genome_id: int | None = None,
        assistant_text: str = "",
        tool_traces: Sequence[Mapping[str, Any]] | None = None,
        touched_paths: Sequence[str] | None = None,
        workspace_path: str = "",
    ) -> dict[str, Any]:
        """Snapshot modified files and metadata right after Kiri finishes a turn."""
        now_ts = float(self._clock())
        paths: list[str] = list(touched_paths or [])
        for tr in tool_traces or ():
            if not isinstance(tr, Mapping):
                continue
            t_name = str(tr.get("name") or tr.get("tool") or tr.get("tool_name") or "").strip().lower()
            if t_name in ("fs_write", "fs_edit"):
                args = tr.get("arguments") or tr.get("args")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        args = None
                if isinstance(args, Mapping):
                    p_val = str(args.get("path") or args.get("file_path") or "").strip()
                    if p_val:
                        paths.append(p_val)

        file_snaps: dict[str, dict[str, str]] = {}
        for raw_p in dict.fromkeys(paths):
            snap = _snapshot_file(raw_p, workspace_path=workspace_path)
            if snap is not None:
                res_p, sha, txt = snap
                file_snaps[res_p] = {"sha256": sha, "content": txt}

        had_warning = bool(_EPISTEMIC_WARNING_RE.search(str(assistant_text or "")))
        entry = {
            "turn_id": f"ut_{uuid.uuid4().hex[:8]}",
            "ts": now_ts,
            "thread_id": str(thread_id or "default"),
            "domain": str(domain or "general"),
            "genome_id": int(genome_id) if genome_id is not None else None,
            "workspace_path": str(workspace_path or ""),
            "touched_files": file_snaps,
            "had_epistemic_warning": had_warning,
            "evaluated": False,
        }
        with self._lock:
            self._recent_turns.append(entry)
            self._stats["turns_observed"] = int(self._stats.get("turns_observed", 0)) + 1
        self._persist()
        if tool_traces:
            forge, reg = self._resolve_tool_forge()
            genesis = self._forge_synapse.observe_tool_sequence(
                tool_traces,
                domain=str(domain or "general"),
                tool_forge=forge,
                registry=reg,
                bus=self._bus,
                is_unsafe_fn=is_sycophantic_or_unsafe_rule,
            )
            if genesis.get("forged"):
                with self._lock:
                    self._stats["forged_tools_generated"] = int(self._stats.get("forged_tools_generated", 0)) + 1
                self._persist()
                entry["forged_tool"] = genesis.get("tool")
        return entry

    async def observe_user_turn(
        self,
        user_text: str,
        *,
        thread_id: str = "default",
        workspace_path: str = "",
    ) -> dict[str, Any]:
        """Evaluate implicit behavioral outcome of the preceding assistant turn before executing the new turn."""
        now_ts = float(self._clock())
        tid = str(thread_id or "default")
        prev: dict[str, Any] | None = None
        with self._lock:
            for item in reversed(self._recent_turns):
                if item.get("thread_id") == tid and not item.get("evaluated"):
                    item["evaluated"] = True
                    prev = dict(item)
                    break
        if prev is None:
            return {"ok": True, "evaluated": False}

        dt = max(0.0, now_ts - float(prev.get("ts", now_ts)))
        domain = str(prev.get("domain") or "general")
        genome_id = prev.get("genome_id")
        evolver = self._resolve(self._prompt_evolver, "prompt_evolver")

        # 1. Check post-turn file rewrites by the user on files Kiri touched
        rewritten_diffs: list[tuple[str, str, str, str]] = []
        if dt <= FILE_REWRITE_WINDOW_S:
            for fpath, old_meta in (prev.get("touched_files") or {}).items():
                cur_snap = _snapshot_file(fpath, workspace_path=workspace_path or prev.get("workspace_path", ""))
                if cur_snap is not None and cur_snap[1] != old_meta.get("sha256"):
                    old_txt = str(old_meta.get("content") or "")
                    new_txt = cur_snap[2]
                    diff_lines = list(
                        difflib.unified_diff(
                            old_txt.splitlines(),
                            new_txt.splitlines(),
                            fromfile="kiri_output",
                            tofile="user_rewrite",
                            lineterm="",
                            n=1,
                        )
                    )
                    if diff_lines:
                        rewritten_diffs.append((fpath, old_txt, new_txt, "\n".join(diff_lines[:40])))

        is_rapid_correction = dt <= CORRECTION_WINDOW_S and bool(_CORRECTION_RE.search(str(user_text or "")))
        had_recent_err = (
            bool(prev.get("had_epistemic_warning"))
            and self._recent_runtime_error_ts >= float(prev.get("ts", 0.0))
        )

        # Ronova Epistemic Catch: Kiri warned about a real bug, user pushed back, and an error fired!
        if had_recent_err and is_rapid_correction:
            with self._lock:
                self._stats["epistemic_catches"] = int(self._stats.get("epistemic_catches", 0)) + 1
            self._persist()
            if evolver is not None and hasattr(evolver, "record_turn_outcome"):
                evolver.record_turn_outcome(domain, genome_id=genome_id, clean_win=True, epistemic_catch=True)
            return {"ok": True, "evaluated": True, "outcome": "epistemic_catch"}

        learned_rule: dict[str, Any] | None = None
        if rewritten_diffs:
            fpath, old_txt, new_txt, diff_preview = rewritten_diffs[0]
            fallback = _deterministic_distill_from_diff(fpath, old_txt, new_txt)
            distilled = await self._distill_rule_on_key2(
                "Distill ONE concise (<22 words) coding style/architecture preference rule from how the user rewrote Kiri's edit. "
                "Output ONLY the concrete imperative rule sentence:\n"
                f"File: {Path(fpath).name}\nDiff:\n{diff_preview[:900]}",
                fallback,
            )
            res_rule = self.upsert_rule(distilled, domain=domain, source="file_rewrite_delta")
            learned_rule = res_rule.get("rule")
            with self._lock:
                self._stats["file_rewrite_deltas"] = int(self._stats.get("file_rewrite_deltas", 0)) + 1
                self._stats["user_corrections"] = int(self._stats.get("user_corrections", 0)) + 1
            self._persist()
            if evolver is not None and hasattr(evolver, "record_turn_outcome"):
                evolver.record_turn_outcome(domain, genome_id=genome_id, clean_win=False, user_corrected=True)
            return {"ok": True, "evaluated": True, "outcome": "file_rewrite_delta", "rule": learned_rule}

        if is_rapid_correction:
            fallback = _deterministic_distill_from_correction(user_text)
            distilled = await self._distill_rule_on_key2(
                "Distill ONE concise (<22 words) standing user preference rule from this user correction. "
                "Output ONLY the concrete imperative rule sentence:\n"
                f"Correction: {str(user_text)[:400]}",
                fallback,
            )
            res_rule = self.upsert_rule(distilled, domain=domain, source="user_correction")
            learned_rule = res_rule.get("rule")
            with self._lock:
                self._stats["user_corrections"] = int(self._stats.get("user_corrections", 0)) + 1
            self._persist()
            if evolver is not None and hasattr(evolver, "record_turn_outcome"):
                evolver.record_turn_outcome(domain, genome_id=genome_id, clean_win=False, user_corrected=True)
            return {"ok": True, "evaluated": True, "outcome": "user_correction", "rule": learned_rule}

        # Clean survival win!
        if bool(_POSITIVE_CONFIRM_RE.search(str(user_text or ""))) or dt >= 15.0:
            with self._lock:
                self._stats["clean_wins"] = int(self._stats.get("clean_wins", 0)) + 1
            self._persist()
            if evolver is not None and hasattr(evolver, "record_turn_outcome"):
                evolver.record_turn_outcome(domain, genome_id=genome_id, clean_win=True, user_corrected=False)
            return {"ok": True, "evaluated": True, "outcome": "clean_win"}

        return {"ok": True, "evaluated": True, "outcome": "neutral"}

    def pin_rule(self, rule_id: str, *, pinned: bool = True) -> dict[str, Any]:
        with self._lock:
            target = next((r for r in self._rules if r.get("id") == rule_id), None)
            if target is None:
                return {"ok": False, "error": f"Rule not found: {rule_id}"}
            target["pinned"] = bool(pinned)
            target["updated_at"] = self._now_iso()
            saved = dict(target)
        self._persist()
        self._emit("user_twin.rule.updated", saved)
        return {"ok": True, "rule": saved}

    def forget_rule(self, rule_id: str) -> dict[str, Any]:
        with self._lock:
            before = len(self._rules)
            self._rules = [r for r in self._rules if r.get("id") != rule_id]
            if len(self._rules) == before:
                return {"ok": False, "error": f"Rule not found: {rule_id}"}
        self._persist()
        self._emit("user_twin.rule.deleted", {"id": rule_id})
        return {"ok": True, "deleted": rule_id}

    def reset(self) -> dict[str, Any]:
        with self._lock:
            self._rules.clear()
            self._recent_turns.clear()
        self._persist()
        self._emit("user_twin.reset", {})
        return {"ok": True, "status": self.get_status()}

    def observe_steward_feedback(self, proposal_kind: str, *, accepted: bool) -> dict[str, Any]:
        """Learn user proactivity preferences from Steward proposal approvals and dismissals."""
        kind = str(proposal_kind or "generic").strip().lower()
        if not kind:
            return {"ok": False, "error": "empty_kind"}
        with self._lock:
            bucket = self._steward_feedback.setdefault(kind, {"accepted": 0, "dismissed": 0})
            if accepted:
                bucket["accepted"] = int(bucket.get("accepted", 0)) + 1
            else:
                bucket["dismissed"] = int(bucket.get("dismissed", 0)) + 1
            self._stats["steward_feedback_observed"] = int(self._stats.get("steward_feedback_observed", 0)) + 1
            acc = int(bucket["accepted"])
            dis = int(bucket["dismissed"])
        self._persist()

        label = kind.replace("_", " ")
        learned: dict[str, Any] | None = None
        if dis >= 2 and dis >= acc * 2:
            res = self.upsert_rule(
                f"Suppress proactive '{label}' nudges unless critical — user consistently dismisses them.",
                domain="steward",
                source="steward_feedback",
                weight=0.78,
            )
            if res.get("ok"):
                learned = res.get("rule")
        elif acc >= 2 and acc > dis:
            res = self.upsert_rule(
                f"User values proactive '{label}' assistance and approves it consistently.",
                domain="steward",
                source="steward_feedback",
                weight=0.76,
            )
            if res.get("ok"):
                learned = res.get("rule")
        return {"ok": True, "kind": kind, "accepted": acc, "dismissed": dis, "rule": learned}

    async def distill_behavioral_profile(
        self,
        *,
        recall_engine: Any = None,
        memory_store: Any = None,
        steward_engine: Any = None,
        use_llm: bool = True,
    ) -> dict[str, Any]:
        """Synthesize standing user behavioral rules from Temporal Recall, Chat History, and Steward Feedback."""
        recall = recall_engine or self._resolve(None, "recall_engine")
        mem = memory_store or self._resolve(None, "memory", "memory_store")
        steward = steward_engine or self._resolve(None, "steward_engine")

        candidates: list[tuple[str, str]] = []  # (rule_text, domain)
        evidence_lines: list[str] = []

        # 1. Temporal Recall: top apps & recurring research domains (7-day window)
        if recall is not None and hasattr(recall, "summarize_activity"):
            try:
                rec_sum = await asyncio.to_thread(recall.summarize_activity, 168.0)
                if isinstance(rec_sum, Mapping):
                    top_apps = [
                        str(a.get("app") or a.get("name") or "").strip() if isinstance(a, Mapping) else str(a).strip()
                        for a in (rec_sum.get("top_apps") or [])[:5]
                    ]
                    top_apps = [a for a in top_apps if a]
                    top_doms = [
                        str(d.get("domain") or d.get("name") or "").strip() if isinstance(d, Mapping) else str(d).strip()
                        for d in (rec_sum.get("top_domains") or [])[:4]
                    ]
                    top_doms = [d for d in top_doms if d]
                    if top_apps:
                        evidence_lines.append(f"Top apps (7d): {', '.join(top_apps[:4])}")
                        if any(tok in " ".join(top_apps).lower() for tok in ("code", "cursor", "antigravity", "terminal", "powershell", "godot", "blender")):
                            candidates.append(
                                (
                                    f"User's primary workspace stack includes {', '.join(top_apps[:3])}; bias defaults toward engineering & technical clarity.",
                                    "coding",
                                )
                            )
                    if top_doms:
                        evidence_lines.append(f"Recurring domains (7d): {', '.join(top_doms[:4])}")
            except Exception:
                logger.debug("UserTwin recall distillation skipped", exc_info=True)

        # 2. Chat history: communication style (brevity, directness, planning cues)
        if mem is not None and (hasattr(mem, "list_trusted_user_chat_turns") or hasattr(mem, "list_chat_messages")):
            try:
                turns: list[Any] = []
                if hasattr(mem, "list_trusted_user_chat_turns"):
                    turns = list(await asyncio.to_thread(mem.list_trusted_user_chat_turns, limit=40, days=14) or [])
                if not turns and hasattr(mem, "list_chat_messages"):
                    turns = list(await asyncio.to_thread(mem.list_chat_messages, limit=40) or [])
                user_msgs = [
                    str(t.get("content") or "").strip()
                    for t in turns
                    if isinstance(t, Mapping) and str(t.get("role") or "").lower() == "user" and str(t.get("content") or "").strip()
                ]
                if len(user_msgs) >= 3:
                    lengths = sorted(len(m) for m in user_msgs)
                    med_len = lengths[len(lengths) // 2]
                    evidence_lines.append(f"Chat turns (14d): {len(user_msgs)}, median_len={med_len} chars")
                    if med_len <= 95:
                        candidates.append(
                            (
                                "User communicates tersely and directly; keep replies crisp, action-first, and free of filler.",
                                "general",
                            )
                        )
                    joined_low = "\n".join(user_msgs).lower()
                    if joined_low.count("plan") >= 2 or "/plan" in joined_low:
                        candidates.append(
                            (
                                "User likes structured plans before big architectural changes; propose concise concrete options before large refactors.",
                                "coding",
                            )
                        )
                    if any(kw in joined_low for kw in ("without me explicitly telling", "handle my system", "autonom")):
                        candidates.append(
                            (
                                "User wants proactive, autonomous system stewardship rather than waiting to be prompted for routine maintenance.",
                                "steward",
                            )
                        )
            except Exception:
                logger.debug("UserTwin chat distillation skipped", exc_info=True)

        # 3. Steward proposal acceptance vs dismissal telemetry
        if steward is not None and hasattr(steward, "get_status"):
            try:
                sst = steward.get_status() or {}
                s_stats = sst.get("stats") if isinstance(sst.get("stats"), Mapping) else {}
                app_n = int(s_stats.get("proposals_approved") or 0)
                dis_n = int(s_stats.get("proposals_dismissed") or 0)
                if app_n + dis_n > 0:
                    evidence_lines.append(f"Steward proposals: approved={app_n}, dismissed={dis_n}")
            except Exception:
                pass
        with self._lock:
            fb_copy = {k: dict(v) for k, v in self._steward_feedback.items()}
        for k_fb, counts in fb_copy.items():
            acc = int(counts.get("accepted") or 0)
            dis = int(counts.get("dismissed") or 0)
            lbl = k_fb.replace("_", " ")
            if dis >= 2 and dis >= acc * 2:
                candidates.append(
                    (f"Suppress proactive '{lbl}' nudges unless critical — user consistently dismisses them.", "steward")
                )
            elif acc >= 2 and acc > dis:
                candidates.append(
                    (f"User values proactive '{lbl}' assistance and approves it consistently.", "steward")
                )

        # 4. Optional Key-2 LLM synthesis rule when evidence is rich and changed since last distillation
        ev_hash = _sha256_text("\n".join(evidence_lines)) if evidence_lines else ""
        if (
            use_llm
            and evidence_lines
            and ev_hash != self._last_distill_evidence_hash
            and self._resolve(self._brain, "brain") is not None
        ):
            llm_prompt = (
                "Distill ONE concise (<22 words) standing user workflow or coding-style rule from this 14-day telemetry. "
                "Output ONLY the concrete imperative rule sentence:\n"
                + "\n".join(f"- {ln}" for ln in evidence_lines[:6])
            )
            fallback_rule = candidates[0][0] if candidates else ""
            if fallback_rule:
                distilled = await self._distill_rule_on_key2(llm_prompt, fallback_rule)
                if distilled and distilled != fallback_rule:
                    candidates.append((distilled, "general"))
            with self._lock:
                self._last_distill_evidence_hash = ev_hash

        applied: list[dict[str, Any]] = []
        vetoed = 0
        for rule_txt, dom in candidates[:5]:
            res = self.upsert_rule(rule_txt, domain=dom, source="behavioral_distillation", weight=0.76)
            if res.get("ok") and isinstance(res.get("rule"), Mapping):
                applied.append(dict(res["rule"]))
            elif res.get("vetoed"):
                vetoed += 1

        with self._lock:
            self._stats["distillations_run"] = int(self._stats.get("distillations_run", 0)) + 1
        self._persist()
        out = {
            "ok": True,
            "rules_upserted": len(applied),
            "vetoed": vetoed,
            "evidence": evidence_lines,
            "rules": applied,
        }
        self._emit("user_twin.distilled", out)
        return out

    def get_status(self) -> dict[str, Any]:
        now_ts = float(self._clock())
        with self._lock:
            rules_out: list[dict[str, Any]] = []
            for r in self._rules:
                item = dict(r)
                item["effective_weight"] = self._effective_weight(r, now_ts)
                rules_out.append(item)
            rules_out.sort(key=lambda x: (1 if x.get("pinned") else 0, float(x["effective_weight"])), reverse=True)
            wins = int(self._stats.get("clean_wins", 0))
            corrs = int(self._stats.get("user_corrections", 0))
            denom = wins + corrs
            survival_rate = round(wins / float(denom), 3) if denom > 0 else 1.0
            return {
                "rules": rules_out,
                "active_directive": self.get_turn_directive("general"),
                "survival_rate": survival_rate,
                "steward_feedback": {k: dict(v) for k, v in self._steward_feedback.items()},
                "promoted_shortcuts": list(getattr(self, "_promoted_shortcuts", {}).values()),
                "stats": dict(self._stats),
            }

    def register_user_twin_tools(
        self,
        registry: ToolRegistry,
        *,
        skills: Sequence[Mapping[str, Any]] | None = None,
        skill_manager: Any = None,
    ) -> None:
        register_user_twin_tools(registry, self, skills=skills, skill_manager=skill_manager)


def register_user_twin_tools(
    registry: ToolRegistry,
    twin: UserTwinEngine,
    *,
    skills: Sequence[Mapping[str, Any]] | None = None,
    skill_manager: Any = None,
) -> None:
    """Register Counterfactual User Twin inspection and rule management tools."""

    async def _twin_status(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        st = twin.get_status()
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "status": st}, ensure_ascii=False, indent=2),
            summary=f"User Twin ({len(st['rules'])} rules, survival={st['survival_rate']:.0%})",
        )

    async def _twin_manage(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "").strip().lower()
        if action == "add":
            res = twin.upsert_rule(
                str(args.get("text") or ""),
                domain=str(args.get("domain") or "general"),
                source="explicit_tool",
                pinned=bool(args.get("pinned", False)),
            )
        elif action in ("pin", "unpin"):
            res = twin.pin_rule(str(args.get("id") or ""), pinned=(action == "pin"))
        elif action == "forget":
            res = twin.forget_rule(str(args.get("id") or ""))
        elif action == "distill":
            res = await twin.distill_behavioral_profile(memory_store=ctx.memory)
        elif action == "reset":
            res = twin.reset()
        else:
            res = {"ok": False, "error": f"Unknown user_twin_manage action: {action!r}"}
        return ToolResult(
            ok=bool(res.get("ok", False)),
            output=json.dumps(res, ensure_ascii=False, indent=2),
            summary=f"User Twin {action}",
        )

    registry.register(
        ToolSpec(
            name="user_twin_status",
            description="Inspect Kiri's Counterfactual User Twin learned taste & invariant rules, implicit turn survival rate, and Ronova anti-sycophancy stats.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            source="user_twin",
            handler=_twin_status,
        )
    )
    registry.register(
        ToolSpec(
            name="user_twin_manage",
            description="Add, pin, unpin, forget, distill from history/recall, or reset learned Counterfactual User Twin taste & invariant rules.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["add", "pin", "unpin", "forget", "distill", "reset"]},
                    "id": {"type": "string"},
                    "text": {"type": "string"},
                    "domain": {"type": "string"},
                    "pinned": {"type": "boolean"},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            source="user_twin",
            handler=_twin_manage,
        )
    )
    async def _twin_promote_shortcut(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        eff_mgr = skill_manager or getattr(ctx, "skill_manager", None)
        raw_slug = str(args.get("slug") or "").strip()
        if raw_slug and not args.get("instructions") and eff_mgr is not None and hasattr(eff_mgr, "read_skill"):
            payload = eff_mgr.read_skill(raw_slug) or {"slug": raw_slug, "name": args.get("name") or raw_slug}
        else:
            payload = dict(args)
        res = promote_skill_to_shortcut(
            payload, twin=twin, skill_manager=eff_mgr, memory=getattr(ctx, "memory", None), tool_registry=registry,
        )
        return ToolResult(
            ok=bool(res.get("ok", False)),
            output=json.dumps(res, ensure_ascii=False, indent=2),
            summary=f"Promote shortcut {raw_slug or payload.get('name') or ''}",
        )

    registry.register(
        ToolSpec(
            name="user_twin_promote_skill_shortcut",
            description="Validate, safety-gate, and promote a skill into a 1-click User Twin shortcut on demand.",
            parameters={
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "instructions": {"type": "string"},
                    "triggers": {"type": "array", "items": {"type": "string"}},
                    "params": {"type": "array", "items": {"type": "string"}},
                    "run_prompt": {"type": "string"},
                    "shortcut_label": {"type": "string"},
                    "verified": {"type": "boolean"},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            source="user_twin",
            handler=_twin_promote_shortcut,
        )
    )
    candidates = skills
    if candidates is None and skill_manager is not None and hasattr(skill_manager, "list_skills"):
        candidates = skill_manager.list_skills()
    twin.last_shortcut_promotions = [
        promote_skill_to_shortcut(sk, twin=twin, skill_manager=skill_manager, tool_registry=registry)
        for sk in (candidates or ())
    ]
