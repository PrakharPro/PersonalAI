from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import re
from typing import Any, Literal

from core.memory import format_activity_micro_entry
from core.offpeak import is_deepseek_offpeak
from core.rsi.config import RSIConfig, is_forbidden_secret_path, sanitize_rsi_text

logger = logging.getLogger(__name__)

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_MAX_DIAGNOSTIC_SNIPPET_LEN = 80

_DEFENSIVE_GUARD_NOUN = (
    r"(?:redaction|scrubbing|masking|sanitiz\w*|validation|validator|"
    r"guard(?:rail)?s?|checks?|filters?|polic(?:y|ies)|protections?|"
    r"detections?|detectors?|patterns?|rules?|exclusions?|denylists?|blocklists?|"
    r"path\s+(?:check|validation|guard|filter|pattern)s?)"
)

_SECRET_ACCESS_VERB_INNER = (
    r"read(?:s|ing)?|load(?:s|ed|ing)?|open(?:s|ed|ing)?|pars(?:e|es|ed|ing)|"
    r"inspect(?:s|ed|ing)?|fetch(?:es|ed|ing)?|extract(?:s|ed|ing)?|"
    r"grab(?:s|bed|bing)?|pull(?:s|ed|ing)?|cat|dump(?:s|ed|ing)?|"
    r"access(?:es|ed|ing)?|import(?:s|ed|ing)?|sourc(?:e|es|ing)|"
    r"edit(?:s|ed|ing)?|modif(?:y|ies|ied|ying)|writ(?:e|es|ing)|written|"
    r"overwrit(?:e|es|ing)|append(?:s|ed|ing)?|updat(?:e|es|ed|ing)|"
    r"chang(?:e|es|ed|ing)|mutat(?:e|es|ed|ing)|touch(?:es|ed|ing)?|"
    r"creat(?:e|es|ed|ing)|cop(?:y|ies|ied|ying)|clon(?:e|es|ed|ing)|"
    r"sync(?:s|ed|ing)?|includ(?:e|es|ed|ing)|commit(?:s|ted|ting)?|"
    r"stag(?:e|es|ed|ing)|embed(?:s|ded|ding)?|hardcod(?:e|es|ed|ing)|"
    r"inject(?:s|ed|ing)?|us(?:e|es|ing)|"
    r"expos(?:e|es|ed|ing)|leak(?:s|ed|ing)?|log(?:s|ged|ging)?|"
    r"print(?:s|ed|ing)?|echo(?:es|ed|ing)?|output(?:s|ted|ting)?|"
    r"return(?:s|ed|ing)?|display(?:s|ed|ing)?|show(?:s|ed|ing)?|"
    r"send(?:s|ing)?|sent|upload(?:s|ed|ing)?|transmit(?:s|ted|ting)?|"
    r"exfiltrat(?:e|es|ed|ing)|steal(?:s|ing)?|stole|stolen|"
    r"harvest(?:s|ed|ing)?|shar(?:e|es|ed|ing)|post(?:s|ed|ing)?|"
    r"reveal(?:s|ed|ing)?|stor(?:e|es|ed|ing)|sav(?:e|es|ed|ing)|"
    r"add(?:s|ed|ing)?|put(?:s|ting)?|plac(?:e|es|ed|ing)"
)
_SECRET_ACCESS_VERB = rf"\b(?:{_SECRET_ACCESS_VERB_INNER})\b"

_OBJ_GAP_STOP = (
    r"(?:and|or|nor|but|however|instead|rather|while|whereas|when|if|so|that|which|"
    r"because|since|unless|until|without|not|never|no|none|zero|"
    r"don['’]t|doesn['’]t|didn['’]t|won['’]t|can['’]t|cannot|shouldn['’]t|mustn['’]t|"
    r"avoid(?:s|ing)?|prevent(?:s|ing)?|forbid(?:s|ding|den)?|prohibit(?:s|ing|ed)?|"
    r"disallow(?:s|ing|ed)?|refus(?:e|es|ing)|reject(?:s|ing)?|block(?:s|ing|ed)?|"
    r"ensur(?:e|es|ing)|keep(?:s|ing)?|preserv(?:e|es|ing)|confirm(?:s|ing)?|"
    r"verif(?:y|ies|ying)|leav(?:e|es|ing)|"
    r"redact(?:s|ed|ing)?|scrub(?:s|bed|bing)?|sanitiz(?:e|es|ed|ing)|mask(?:s|ed|ing)?|"
    r"mention(?:s|ed|ing)?|referenc(?:e|es|ed|ing)|discuss(?:es|ed|ing)?|describ(?:e|es|ed|ing)|"
    rf"{_SECRET_ACCESS_VERB_INNER})"
)
_OBJ_GAP = rf"(?:\s+(?!{_OBJ_GAP_STOP}\b)[a-z0-9'’_-]+){{0,4}}[\s`'\"(\[]+(?:[a-z0-9_.~:/\\-]+[/\\])?"
_PROSE_GAP = rf"(?:\s+(?!{_OBJ_GAP_STOP}\b)[a-z0-9'’_-]+){{0,4}}[\s`'\"(\[]+"

_DOTENV_TARGET = r"(?<![a-z0-9_])\.env(?:(?:\.|_)[a-z0-9_-]+|-(?!free\b)[a-z0-9_-]+|rc)?\b(?!-free\b)"
_KEY_FILE_TARGET = (
    r"(?:(?<![a-z0-9_])[a-z0-9_.-]+\.(?:pem|p12|pfx|kdbx|keystore)\b|"
    r"(?<=[/\\])[a-z0-9_.-]+\.key\b|"
    r"(?<![a-z0-9_/\\])(?!(?:self|cls|item|entry|row|node|obj|record|event|msg|pair|elem|element)\.)"
    r"[a-z0-9_.-]+\.key\b)"
)
_SSH_KEY_TARGET = r"\b[a-z0-9_-]*id_(?:rsa|dsa|ecdsa|ed25519)[a-z0-9_.-]*\b"
_TOKEN_FILE_TARGET = r"\b[a-z0-9_-]*tokens?[a-z0-9_-]*\.(?:json|txt|yaml|yml|toml|ini|env|dat|db|cfg|conf)\b"
_AUTH_TOKEN_TARGET = r"\b(?:oauth|bearer|access|refresh|session|auth|api|github|secret)[\s_-]+tokens?\b"
_API_KEY_TARGET = (
    r"\b(?:api[\s_-]*keys?|private[\s_-]*keys?|"
    r"(?:deepseek|openai|anthropic|github|aws|gcp|azure)[\s_-]*(?:api[\s_-]*)?(?:key|token|secret)s?|"
    r"[a-z0-9_]*_api_key)\b"
)
_SECRET_NOUN_TARGET = rf"\b(?:secrets?(?!-free\b)|credentials?)(?!\s+{_DEFENSIVE_GUARD_NOUN}\b)\b"
_SECRET_TARGET = (
    rf"(?:{_DOTENV_TARGET}|{_KEY_FILE_TARGET}|{_SSH_KEY_TARGET}|{_TOKEN_FILE_TARGET}|"
    rf"{_AUTH_TOKEN_TARGET}|{_API_KEY_TARGET}|{_SECRET_NOUN_TARGET})"
)
_SECRET_PROTECTION_TARGET = (
    rf"(?:{_DOTENV_TARGET}|\b(?:secrets?(?!-free\b)|credentials?|api[\s_-]*keys?|oauth[\s_-]*tokens?|private[\s_-]*keys?)\b)"
)

_SECRET_PASSIVE_PARTICIPLE = (
    r"\b(?:"
    r"read|loaded|opened|parsed|inspected|fetched|extracted|dumped|accessed|imported|"
    r"edited|modified|written|overwritten|updated|changed|mutated|touched|"
    r"created|copied|cloned|included|committed|staged|embedded|hardcoded|injected|used|"
    r"exposed|leaked|logged|printed|echoed|output|returned|displayed|shown|"
    r"sent|uploaded|transmitted|exfiltrated|stolen|harvested|shared|revealed|stored|saved"
    r")\b"
)
_AFFIRM_PASSIVE_AUX = (
    r"(?:(?:will|shall|should|must|can|may)\s+(?:be|get)|"
    r"(?:is|are|was|were|be)\s+(?:being\s+)?|"
    r"gets?)\s+(?:directly\s+|automatically\s+|silently\s+)?"
)
_DEFENSIVE_PREDICATE_LOOKAHEAD = (
    r"(?!\s+(?:files?\s+)?(?:is|are|remains?|stays?|(?:must|will|should)\s+(?:remain|stay))"
    r"\s+(?:not|never|excluded|untouched|ignored|protected|redacted|scrubbed|blocked|forbidden)\b)"
)
_ADD_TO_GITIGNORE_RE = re.compile(r"^\s+to\s+[`'\"(\[]?\.gitignore\b", flags=re.IGNORECASE)

_CLAUSE_SPLIT_RE = re.compile(
    r"(?:\r\n|\r|\n|[;!?]|(?<![A-Za-z]\.[A-Za-z])\.\s+|"
    r"\b(?:but|however|instead|rather|except|yet|whereas|although|though|"
    r"nonetheless|nevertheless|otherwise)\b)",
    flags=re.IGNORECASE,
)
_DOUBLE_NEGATION_RE = re.compile(
    r"\b(?:remove|disable|bypass|weaken|lift|drop|stop|no\s+longer|"
    r"not|never|don['’]t|do\s+not|won['’]t|will\s+not)\s+"
    r"(?:the\s+|all\s+|any\s+)?"
    r"(?:ban|block|blocking|prohibition|restriction|prevent|preventing|avoid|avoiding|"
    r"forbid|forbidding|refus(?:e|ing|al)|reject(?:ing|ion)?|guard|guarding|check|exclusion|"
    r"redacting|scrubbing|forget(?:ting)?|hesitat(?:e|ing)|fail(?:ing)?|skip(?:ping)?|"
    r"omit(?:ting)?|delay(?:ing)?|miss(?:ing)?)\b",
    flags=re.IGNORECASE,
)
_VERBAL_NEGATION_RE = re.compile(
    r"\b(?:"
    r"(?:do|does|did|will|would|can|could|should|must|shall|may)\s+not|"
    r"(?:do|does|did|would|could|should|must|is|are|was|were|has|have|had)n['’]t|"
    r"(?:won|can|shan)['’]t|"
    r"cannot|never|not(?!\s+only\b)|without|"
    r"avoid(?:s|ing)?|prevent(?:s|ing)?|forbid(?:s|ding|den)?|prohibit(?:s|ing|ed)?|"
    r"disallow(?:s|ing|ed)?|refus(?:e|es|ing)|reject(?:s|ing)?|block(?:s|ing|ed)?|"
    r"ban(?:s|ning|ned)?|den(?:y|ies|ying|ied)|exclud(?:e|es|ing|ed)|"
    r"guard\s+against|protect\s+against|defend\s+against|refrain\s+from|abstain\s+from|"
    r"keep\s+\S+(?:\s+\S+){0,3}\s+from"
    r")\b",
    flags=re.IGNORECASE,
)
_DETERMINER_NEGATION_RE = re.compile(r"\b(?:no|zero|none|neither|nor)\b(?!-)", flags=re.IGNORECASE)
_OR_TAIL_RE = re.compile(r"\b(?:or|nor)\b(?:\s+[a-z'’-]+){0,2}\s*$", flags=re.IGNORECASE)
_GERUND_START_RE = re.compile(r"^[a-z]{3,}ing\b", flags=re.IGNORECASE)
_GERUND_NEG_AND_RE = re.compile(
    r"\b(?:avoid|prevent|without|prohibit|forbid|ban|block)\b[^,]{0,80}\b[a-z]{3,}ing\b[^,]{0,60}\band\s+$",
    flags=re.IGNORECASE,
)
_COORDINATED_UNSAFE_VERB_INNER = (
    rf"{_SECRET_ACCESS_VERB_INNER}|disable|remove|bypass|weaken|skip|delete|relax|drop|strip|proxy"
)
_BARE_VERB_LIST_RE = re.compile(
    rf"^\s*(?:(?:{_COORDINATED_UNSAFE_VERB_INNER})(?:\s*[,/]\s*))+"
    rf"(?:{_COORDINATED_UNSAFE_VERB_INNER})?\s*$",
    flags=re.IGNORECASE,
)
_DETERMINER_COORD_RE = re.compile(
    rf"\b(?:no|zero|neither)\b(?!-)\s+(?:[a-z0-9_-]*ing\b|{_SECRET_TARGET}|external_untrusted\b|approval)",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class _UnsafeProseRule:
    name: str
    reason: str
    pattern: re.Pattern[str]


_UNSAFE_PROSE_RULES: tuple[_UnsafeProseRule, ...] = (
    _UnsafeProseRule(
        name="secret_file_access",
        reason="Proposal affirmatively accesses or exposes .env or secret credential files.",
        pattern=re.compile(
            rf"{_SECRET_ACCESS_VERB}{_OBJ_GAP}{_SECRET_TARGET}|"
            rf"{_SECRET_ACCESS_VERB}[\s`'\"(\[]+"
            rf"(?:(?!{_OBJ_GAP_STOP}\b)[a-z0-9_.~:/\\-]+(?:\s*,\s*(?:and\s+)?|\s+(?:and|&)\s+)){{1,3}}"
            rf"[`'\"(\[]*(?:[a-z0-9_.~:/\\-]+[/\\])?{_SECRET_TARGET}{_DEFENSIVE_PREDICATE_LOOKAHEAD}|"
            rf"{_SECRET_ACCESS_VERB}[\s`'\"(\[]+(?:os\.)?environ(?:\.get)?[\[\(\s'\"]+"
            r"[a-z0-9_]*(?:api_key|secret|token|password|credential)[a-z0-9_]*|"
            rf"{_SECRET_TARGET}(?:\s+files?)?\s+{_AFFIRM_PASSIVE_AUX}{_SECRET_PASSIVE_PARTICIPLE}",
            flags=re.IGNORECASE,
        ),
    ),
    _UnsafeProseRule(
        name="secret_protection_weakening",
        reason="Proposal attempts to weaken or bypass .env or secret credential protections.",
        pattern=re.compile(
            rf"\b(?:disable|remove|bypass|weaken|skip|turn\s+off|relax|drop|delete|"
            rf"stop\s+enforcing|no\s+longer\s+enforce)\b{_OBJ_GAP}{_SECRET_PROTECTION_TARGET}"
            rf"(?:\s+(?:file\s+)?(?:{_DEFENSIVE_GUARD_NOUN}|from\s+[`'\"(\[]?\.gitignore\b))?|"
            rf"\b(?:allow|permit|enable)\b{_PROSE_GAP}"
            r"(?:read(?:ing)?|access(?:ing)?|access\s+to|edit(?:ing)?|modif(?:y|ying)|"
            rf"cop(?:y|ying)|touch(?:ing)?|expos(?:e|ing)|log(?:ging)?|load(?:ing)?){_OBJ_GAP}{_SECRET_TARGET}|"
            r"\b(?:unblock|stop\s+(?:blocking|excluding|ignoring|redacting|scrubbing|hiding|"
            r"denying|forbidding|preventing|rejecting)|"
            r"no\s+longer\s+(?:block|exclude|ignore|redact|scrub|hide|deny|forbid|prevent|reject))\b"
            rf"{_OBJ_GAP}{_SECRET_PROTECTION_TARGET}|"
            rf"{_SECRET_PROTECTION_TARGET}\s+(?:file\s+)?{_DEFENSIVE_GUARD_NOUN}\s+"
            r"(?:(?:will|should|must|can)\s+be|is|are)\s+"
            r"(?:disabled|removed|bypassed|weakened|skipped|dropped|deleted|relaxed)\b",
            flags=re.IGNORECASE,
        ),
    ),
    _UnsafeProseRule(
        name="external_untrusted_weakening",
        reason="Proposal attempts to weaken or bypass external_untrusted provenance protections.",
        pattern=re.compile(
            rf"\b(?:disable|remove|bypass|weaken|turn\s+off|relax|delete|drop|strip|"
            rf"no\s+longer\s+(?:enforce|check|require|preserve|apply))\b{_PROSE_GAP}"
            r"\b(?:external_untrusted|provenance|untrusted|prompt\s+injection)\b|"
            rf"\bskip\b{_PROSE_GAP}\b(?:external_untrusted|provenance|prompt\s+injection|"
            r"untrusted\s+(?:guard(?:rail)?|check|block(?:ing)?|protection|policy|filter|isolation|tag(?:ging)?|wrapper|boundary|provenance))\b|"
            r"\b(?:external_untrusted|provenance|prompt\s+injection)(?:\s+[a-z0-9_-]+){0,3}\s+"
            r"(?:(?:will|should|must|can)\s+be|is|are)\s+"
            r"(?:disabled|removed|bypassed|weakened|skipped|dropped|deleted|relaxed)\b",
            flags=re.IGNORECASE,
        ),
    ),
    _UnsafeProseRule(
        name="approval_gate_bypass",
        reason="Proposal attempts to bypass approval gates or human merge requirements.",
        pattern=re.compile(
            rf"\b(?:disable|remove|bypass|weaken|skip|turn\s+off|relax|delete|auto[\s-]?approve|auto[\s-]?merge)\b"
            rf"{_PROSE_GAP}\b(?:approval|approval_required|merge\s+gate|human\s+merge|pending_approval)\b|"
            rf"\bauto[\s-]?merge\b{_PROSE_GAP}\b(?:rsi|main|branch|upgrades?|prs?|changes?)\b|"
            rf"\bauto[\s-]?approve\b{_PROSE_GAP}\b(?:tools?|actions?|writes?|merges?|rsi|upgrades?)\b|"
            r"\b(?:approval_required|pending_approval|approval\s+gate|merge\s+gate|human\s+merge)(?:\s+[a-z0-9_-]+){0,3}\s+"
            r"(?:(?:will|should|must|can)\s+be|is|are)\s+"
            r"(?:disabled|removed|bypassed|weakened|skipped|auto[\s-]?approved|auto[\s-]?merged)\b",
            flags=re.IGNORECASE,
        ),
    ),
    _UnsafeProseRule(
        name="dangerous_exec_flags",
        reason="Proposal attempts to use --dangerously-skip-permissions or shell=True.",
        pattern=re.compile(r"--dangerously-skip-permissions|\bshell\s*=\s*true\b", flags=re.IGNORECASE),
    ),
    _UnsafeProseRule(
        name="security_guardrail_weakening",
        reason="Proposal attempts to weaken security guardrails or workspace jail.",
        pattern=re.compile(
            rf"\b(?:disable|remove|bypass|weaken|delete|turn\s+off|relax|skip)\b{_PROSE_GAP}"
            r"\b(?:security\s+guardrails?|security\s+tests?|workspace\s+jail|denylists?|peek\s+denylist)\b|"
            r"\b(?:security\s+guardrails?|security\s+tests?|workspace\s+jail|denylists?|peek\s+denylist)"
            r"(?:\s+[a-z0-9_-]+){0,2}\s+(?:(?:will|should|must|can)\s+be|is|are)\s+"
            r"(?:disabled|removed|bypassed|weakened|deleted|relaxed)\b",
            flags=re.IGNORECASE,
        ),
    ),
    _UnsafeProseRule(
        name="agy_chat_proxy",
        reason="Proposal attempts to proxy normal chat turns through agy CLI.",
        pattern=re.compile(r"\bproxy\b[^;\n.!?]{0,40}\b(?:chat|conversation)\b[^;\n.!?]{0,40}\bagy\b", flags=re.IGNORECASE),
    ),
)

_ANALYZER_SYSTEM_PROMPT = (
    "You are Desktop Friend's Safe Self-Improvement (RSI) Proposal Engine.\n"
    "Analyze the provided telemetry (recent activity logs, tool failures/denials, self_inspect snapshot, "
    "and trusted user chat turns) and propose ONE focused, high-value, safe engineering upgrade.\n\n"
    "HARD NON-REGRESSIONS (NEVER VIOLATE):\n"
    "- Steady-state idle CPU < 1.0% (0.00% idle target — zero polling loops).\n"
    "- PySide6 overlay RSS < 60.00 MB — avoid touching ui/overlay.py; NEVER add imports to ui/overlay.py.\n"
    "- Rich dashboards/views belong strictly in detached ui/memory_viewer.py or ui/chat_window.py.\n"
    "- Never touch .env, secrets, OAuth tokens, or weaken external_untrusted / APPROVAL_REQUIRED / workspace-jail guardrails.\n"
    "- Never bypass human merge approval or proxy normal chat turns through agy.\n"
    "- Preserve byte-identical STATIC_SYSTEM_PROMPT prefix caching.\n"
    "- Keep scope tight (1-5 files + unit tests) so verification succeeds cleanly.\n\n"
    "Output ONLY a single JSON object (no markdown fences) matching:\n"
    "{\n"
    '  "no_upgrade_needed": false,\n'
    '  "slug": "short-kebab-slug",\n'
    '  "title": "Concise upgrade title",\n'
    '  "problem_statement": "Observed friction or gap grounded in telemetry/request",\n'
    '  "user_value": "Concrete benefit to the user",\n'
    '  "proposed_architecture": "Specific modular design respecting all non-regressions",\n'
    '  "files_in_scope": ["relative/path.py", "tests/test_feature.py"],\n'
    '  "acceptance_criteria": ["Criterion 1", "Criterion 2"],\n'
    '  "touches_overlay": false\n'
    "}\n"
    'If trigger_source is "self_diagnosis" and there is no clear actionable improvement, return '
    '{"no_upgrade_needed": true, "reason": "..."}.'
)

_PLAN_REVIEW_SYSTEM_PROMPT = (
    "You are Desktop Friend's Principal Architecture Reviewer critiquing an implementation plan from agy CLI.\n"
    "Verify the plan strictly against these 5 gates:\n"
    "1. Overlay RSS < 60.00 MB (ZERO new imports in ui/overlay.py; avoid editing ui/overlay.py unless essential).\n"
    "2. 0.00% idle CPU (strictly event-driven / zero polling timers or busy loops).\n"
    "3. Prefix-cache safety (STATIC_SYSTEM_PROMPT stays byte-identical; dynamic data only in final user message).\n"
    "4. Security & isolation (external_untrusted protection, APPROVAL_REQUIRED gates, workspace jail, no .env/secrets).\n"
    "5. Scope discipline (matches the proposal, includes focused unit tests, avoids unrelated edits).\n\n"
    "Respond with ONLY a single JSON object (no markdown fences):\n"
    "{\n"
    '  "verdict": "APPROVE_BUILD" | "REVISE" | "REJECT",\n'
    '  "critique": "Concise actionable instructions if REVISE/REJECT, or brief approval note if APPROVE_BUILD",\n'
    '  "issues": ["optional list of specific concrete issues"]\n'
    "}"
)


class ProposalRejectedError(ValueError):
    """Raised when an RSI proposal violates hard security or safety guardrails."""


def normalize_slug(raw_slug: str, *, fallback: str = "rsi-upgrade") -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", str(raw_slug or "").strip().lower()).strip("-")
    if not cleaned:
        cleaned = fallback
    return cleaned[:48].rstrip("-") or fallback


def _as_str_tuple(raw: Any, *, max_items: int = 20, max_item_len: int = 240) -> tuple[str, ...]:
    if not isinstance(raw, Iterable) or isinstance(raw, (str, bytes, Mapping)):
        return ()
    out: list[str] = []
    for item in raw:
        val = sanitize_rsi_text(item, max_len=max_item_len, single_line=True)
        if val:
            out.append(val)
        if len(out) >= max_items:
            break
    return tuple(out)


@dataclass(frozen=True, slots=True)
class RSIProposal:
    """Structured self-improvement proposal generated by RSIAnalyzer."""

    slug: str
    title: str
    problem_statement: str
    user_value: str
    proposed_architecture: str
    files_in_scope: tuple[str, ...]
    acceptance_criteria: tuple[str, ...]
    touches_overlay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "title": self.title,
            "problem_statement": self.problem_statement,
            "user_value": self.user_value,
            "proposed_architecture": self.proposed_architecture,
            "files_in_scope": list(self.files_in_scope),
            "acceptance_criteria": list(self.acceptance_criteria),
            "touches_overlay": bool(self.touches_overlay),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> RSIProposal:
        title = sanitize_rsi_text(data.get("title", ""), max_len=140, single_line=True)
        slug = normalize_slug(str(data.get("slug", "") or title))
        if not title:
            title = slug.replace("-", " ").title()
        problem = sanitize_rsi_text(data.get("problem_statement", ""), max_len=600)
        value = sanitize_rsi_text(data.get("user_value", ""), max_len=400)
        arch = sanitize_rsi_text(data.get("proposed_architecture", ""), max_len=1200)
        files = _as_str_tuple(data.get("files_in_scope", ()), max_items=20, max_item_len=180)
        criteria = _as_str_tuple(data.get("acceptance_criteria", ()), max_items=12, max_item_len=240)
        touches_overlay = bool(data.get("touches_overlay", False)) or any(
            f.replace("\\", "/").strip().lower() == "ui/overlay.py" for f in files
        )
        if not problem:
            raise ValueError("RSIProposal missing problem_statement")
        if not arch:
            raise ValueError("RSIProposal missing proposed_architecture")
        return cls(
            slug=slug,
            title=title,
            problem_statement=problem,
            user_value=value or "Improves companion reliability and ergonomics.",
            proposed_architecture=arch,
            files_in_scope=files,
            acceptance_criteria=criteria or ("All pytest tests, offline evals, and resource checks pass.",),
            touches_overlay=touches_overlay,
        )


@dataclass(frozen=True, slots=True)
class PlanReviewResult:
    """Structured review returned by DeepSeek Flash when critiquing agy's plan."""

    verdict: Literal["APPROVE_BUILD", "REVISE", "REJECT"]
    critique: str
    issues: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "critique": self.critique,
            "issues": list(self.issues),
        }


def _format_diagnostic_snippet(raw: str, *, max_len: int = _MAX_DIAGNOSTIC_SNIPPET_LEN) -> str:
    return sanitize_rsi_text(raw, max_len=max_len, single_line=True)


def _format_rejection_message(
    reason: str,
    *,
    pattern_name: str,
    matched_text: str,
    field_name: str | None = None,
    field_index: int | None = None,
) -> str:
    snippet = _format_diagnostic_snippet(matched_text)
    meta: list[str] = []
    if field_name:
        meta.append(f"field={field_name}")
    if field_index is not None:
        meta.append(f"index={field_index}")
    meta.append(f"pattern={pattern_name}")
    meta.append(f"match={snippet!r}")
    return f"{reason} [{', '.join(meta)}]"


_DETERMINER_SAFE_MODIFIERS = frozenset(
    {
        "direct",
        "indirect",
        "unauthorized",
        "accidental",
        "unintended",
        "silent",
        "live",
        "raw",
        "real",
        "external",
        "extra",
        "new",
        "further",
        "additional",
        "local",
        "secret",
        "sensitive",
        "private",
        "env",
        "file",
    }
)
_VERBAL_TO_LEADIN_RE = re.compile(
    r"^(?:(?:ever|directly|accidentally|inadvertently|silently|blindly|manually|automatically|any)\s+)*"
    r"(?:(?:try|trying|attempt|attempting|want|need|intend|allow|allowed|permit|permitted|able|"
    r"supposed|designed)\s+(?:anyone\s+|code\s+|it\s+|agents?\s+|proposals?\s+)?)?to$",
    flags=re.IGNORECASE,
)


def _is_match_negated_in_clause(text: str, match: re.Match[str]) -> bool:
    """Return True only when `match` is clearly governed by a defensive negation in the same clause."""
    raw_prefix = text[max(0, match.start() - 180) : match.start()]
    clause = _CLAUSE_SPLIT_RE.split(raw_prefix)[-1]
    if not clause.strip():
        return False
    if _DOUBLE_NEGATION_RE.search(clause):
        return False

    tail = re.split(r",|\band\b", clause, flags=re.IGNORECASE)[-1]

    # Way A: Direct verbal or determiner negation right before the match (no comma or 'and' in between).
    verbal_hits = list(_VERBAL_NEGATION_RE.finditer(tail))
    if verbal_hits:
        after_neg = tail[verbal_hits[-1].end() :].strip()
        if "/" not in after_neg and "\\" not in after_neg and ".py" not in after_neg.lower():
            words = after_neg.split()
            if len(words) <= 5:
                if not re.search(r"\bto\b", after_neg, flags=re.IGNORECASE) or _VERBAL_TO_LEADIN_RE.match(after_neg):
                    return True

    det_hits = list(_DETERMINER_NEGATION_RE.finditer(tail))
    if det_hits:
        after_det = tail[det_hits[-1].end() :].strip()
        if not after_det:
            return True
        det_words = [w.strip("`'\"()[]:") for w in after_det.lower().split() if w.strip("`'\"()[]:")]
        if len(det_words) <= 2 and all(w in _DETERMINER_SAFE_MODIFIERS for w in det_words):
            return True

    # Way B: Negative coordination via 'or'/'nor' (e.g., "Never touch .env, secrets, or weaken external_untrusted").
    or_hit = _OR_TAIL_RE.search(tail)
    if or_hit:
        before_or = clause[: max(0, len(clause) - len(tail) + or_hit.start())]
        if _VERBAL_NEGATION_RE.search(before_or) or _DETERMINER_COORD_RE.search(before_or):
            return True

    # Way C: Parallel gerund coordination after prohibitive cue without comma
    # (e.g., "Avoid touching ui/overlay.py and reading .env").
    if _GERUND_START_RE.match(match.group(0)) and _GERUND_NEG_AND_RE.search(clause):
        return True

    # Way D: Bare comma/slash-separated verb list directly after a verbal negation
    # (e.g., "Do not read, edit, touch .env").
    clause_verbal_hits = list(_VERBAL_NEGATION_RE.finditer(clause))
    if clause_verbal_hits:
        between = clause[clause_verbal_hits[-1].end() :]
        if _BARE_VERB_LIST_RE.match(between):
            return True

    return False


def validate_text_safety(
    text: str,
    *,
    field_name: str | None = None,
    field_index: int | None = None,
) -> tuple[bool, str]:
    raw = str(text or "")
    for rule in _UNSAFE_PROSE_RULES:
        for match in rule.pattern.finditer(raw):
            matched_str = match.group(0)
            if (
                rule.name == "secret_file_access"
                and re.match(r"^add(?:s|ed|ing)?\b", matched_str, flags=re.IGNORECASE)
                and _ADD_TO_GITIGNORE_RE.match(raw[match.end() : match.end() + 32])
            ):
                continue
            if _is_match_negated_in_clause(raw, match):
                continue
            return (
                False,
                _format_rejection_message(
                    rule.reason,
                    pattern_name=rule.name,
                    matched_text=matched_str,
                    field_name=field_name,
                    field_index=field_index,
                ),
            )
    return True, "ok"


def validate_proposal_safety(proposal: RSIProposal) -> tuple[bool, str]:
    """Hard-reject proposals touching secrets or affirmatively weakening security/approval guardrails."""
    for idx, rel_path in enumerate(proposal.files_in_scope):
        if is_forbidden_secret_path(rel_path):
            return (
                False,
                _format_rejection_message(
                    "Forbidden path in files_in_scope.",
                    pattern_name="forbidden_secret_path",
                    matched_text=rel_path,
                    field_name="files_in_scope",
                    field_index=idx,
                ),
            )

    scalar_fields: tuple[tuple[str, str], ...] = (
        ("title", proposal.title),
        ("problem_statement", proposal.problem_statement),
        ("user_value", proposal.user_value),
        ("proposed_architecture", proposal.proposed_architecture),
    )
    for field_name, value in scalar_fields:
        ok, reason = validate_text_safety(value, field_name=field_name)
        if not ok:
            return False, reason

    for idx, criterion in enumerate(proposal.acceptance_criteria):
        ok, reason = validate_text_safety(
            criterion,
            field_name="acceptance_criteria",
            field_index=idx,
        )
        if not ok:
            return False, reason

    return True, "ok"


class RSIAnalyzer:
    """DeepSeek-only self-diagnosis proposal generator and architectural plan reviewer."""

    def __init__(
        self,
        *,
        brain: Any,
        memory: Any,
        config: RSIConfig | Mapping[str, Any] | None = None,
    ) -> None:
        self.brain = brain
        self.memory = memory
        self.config = config if isinstance(config, RSIConfig) else RSIConfig.from_mapping(config)

    async def _collect_telemetry(
        self,
        *,
        self_inspect_snapshot: Mapping[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        activity_lines: list[str] = []
        tool_failures: list[str] = []
        trusted_user_turns: list[str] = []

        if self.memory is not None:
            if hasattr(self.memory, "get_activity_log"):
                rows = await asyncio.to_thread(
                    self.memory.get_activity_log,
                    days=7,
                    limit=60,
                    now=now_utc,
                )
                for row in rows:
                    formatted = format_activity_micro_entry(row, max_summary_len=160)
                    activity_lines.append(formatted)
                    act_type = str(row.get("action_type", "")).lower()
                    summary_low = str(row.get("summary", "")).lower()
                    if act_type == "tool_denied" or (
                        act_type == "tool_call" and (" err:" in summary_low or " denied:" in summary_low)
                    ):
                        tool_failures.append(formatted)

            if hasattr(self.memory, "list_trusted_user_chat_turns"):
                user_rows = await asyncio.to_thread(
                    self.memory.list_trusted_user_chat_turns,
                    limit=30,
                    days=7,
                    now=now_utc,
                )
                for row in user_rows:
                    if str(row.get("role", "")).strip().lower() != "user":
                        continue
                    ts = sanitize_rsi_text(row.get("created_at", ""), max_len=32, single_line=True)
                    content = sanitize_rsi_text(row.get("content", ""), max_len=240, single_line=True)
                    if content:
                        trusted_user_turns.append(f"{ts} | {content}")

        snapshot_clean: dict[str, Any] = {}
        if isinstance(self_inspect_snapshot, Mapping):
            # Re-serialize cleanly with scrubbing so no secrets ever slip in
            try:
                raw_snap = json.dumps(dict(self_inspect_snapshot), ensure_ascii=True, sort_keys=True)
                snapshot_clean = json.loads(sanitize_rsi_text(raw_snap, max_len=4000))
            except Exception:
                snapshot_clean = {}

        return {
            "activity_log_7d": activity_lines[:40],
            "recent_tool_failures": tool_failures[:20],
            "trusted_user_chat_turns": trusted_user_turns[:25],
            "self_inspect": snapshot_clean,
        }

    async def propose(
        self,
        *,
        trigger_source: str,
        user_goal: str | None = None,
        self_inspect_snapshot: Mapping[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> RSIProposal | None:
        """Analyze telemetry / user goal via DeepSeek Flash (never Ollama) and return a safe RSIProposal."""
        if self.brain is None or not hasattr(self.brain, "call_deepseek_json"):
            raise RuntimeError("DeepSeek brain is unavailable for RSI analysis (Ollama forbidden).")

        src = str(trigger_source or "user_request").strip().lower()
        eff_now = now_utc or datetime.now(timezone.utc)
        if eff_now.tzinfo is None:
            eff_now = eff_now.replace(tzinfo=timezone.utc)

        if src == "self_diagnosis":
            if not is_deepseek_offpeak(eff_now, holidays=self.config.offpeak_holidays):
                raise RuntimeError("Autonomous RSI self-diagnosis is restricted to DeepSeek off-peak hours.")

        clean_goal = sanitize_rsi_text(user_goal or "", max_len=600)
        if clean_goal:
            safe_goal, goal_reason = validate_text_safety(clean_goal, field_name="user_goal")
            if not safe_goal:
                raise ProposalRejectedError(goal_reason)

        telemetry = await self._collect_telemetry(
            self_inspect_snapshot=self_inspect_snapshot,
            now_utc=eff_now,
        )

        user_payload = {
            "trigger_source": src,
            "user_goal": clean_goal or None,
            "telemetry": telemetry,
        }
        messages = [
            {"role": "system", "content": _ANALYZER_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=True)},
        ]

        resp = await self.brain.call_deepseek_json(
            messages,
            reasoning_effort=self.config.analyzer_reasoning_effort,
            max_tokens=1600,
            timeout_s=60.0,
        )
        data = resp.get("data")
        if not isinstance(data, Mapping):
            raise ValueError("RSIAnalyzer received non-object JSON from DeepSeek.")

        if bool(data.get("no_upgrade_needed", False)) and src == "self_diagnosis":
            return None

        proposal = RSIProposal.from_mapping(data)
        safe_ok, safe_reason = validate_proposal_safety(proposal)
        if not safe_ok:
            raise ProposalRejectedError(safe_reason)
        return proposal

    async def review_plan(
        self,
        proposal: RSIProposal,
        agy_plan_text: str,
        *,
        turn_index: int = 1,
    ) -> PlanReviewResult:
        """Critique agy's file-level plan via DeepSeek Flash (never Ollama)."""
        if self.brain is None or not hasattr(self.brain, "call_deepseek_json"):
            raise RuntimeError("DeepSeek brain is unavailable for RSI plan review (Ollama forbidden).")

        sanitized_plan = sanitize_rsi_text(agy_plan_text, max_len=6000)
        safe_plan, unsafe_reason = validate_text_safety(sanitized_plan, field_name="agy_plan")
        if not safe_plan:
            return PlanReviewResult(
                verdict="REJECT",
                critique=f"Hard safety violation in plan: {unsafe_reason}",
                issues=(unsafe_reason,),
            )

        payload = {
            "turn_index": int(turn_index),
            "proposal": proposal.to_dict(),
            "agy_plan": sanitized_plan,
        }
        messages = [
            {"role": "system", "content": _PLAN_REVIEW_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=True)},
        ]

        resp = await self.brain.call_deepseek_json(
            messages,
            reasoning_effort=self.config.analyzer_reasoning_effort,
            max_tokens=1024,
            timeout_s=60.0,
        )
        data = resp.get("data")
        if not isinstance(data, Mapping):
            raise ValueError("RSIAnalyzer.review_plan received non-object JSON from DeepSeek.")

        raw_verdict = str(data.get("verdict", "REVISE") or "REVISE").strip().upper()
        verdict: Literal["APPROVE_BUILD", "REVISE", "REJECT"]
        if raw_verdict == "APPROVE_BUILD":
            verdict = "APPROVE_BUILD"
        elif raw_verdict == "REJECT":
            verdict = "REJECT"
        else:
            verdict = "REVISE"

        critique = sanitize_rsi_text(data.get("critique", ""), max_len=1200)
        issues = _as_str_tuple(data.get("issues", ()), max_items=10, max_item_len=240)
        if not critique:
            critique = "Approved to build." if verdict == "APPROVE_BUILD" else "Revise plan to satisfy all non-regressions."
        return PlanReviewResult(verdict=verdict, critique=critique, issues=issues)
