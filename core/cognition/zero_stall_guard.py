"""Context-aware tool retention, bias-to-action directives, and fake-action stall recovery."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any, Final

BACKGROUND_CHAT_NOISE_SOURCES: Final[frozenset[str]] = frozenset(
    {
        "rsi_engine",
        "background_worker",
        "curiosity_wondering",
        "episodic_recall",
        "project_orchestrator",
    }
)

FULL_AUTO_EXECUTION_DIRECTIVE: Final[str] = (
    "[FULL_AUTO EXECUTION CONTRACT]\n"
    "- Execute safe read, probe, search, shell, file, and app/browser actions directly with your tools — "
    "do NOT stop to ask 'Want me to check X?' when a fast read or check answers it.\n"
    "- NEVER print a runnable PowerShell/bash/Python snippet claiming 'Checking...' or asking the user to run it "
    "when you have tools attached; invoke the tool immediately and report the verified result.\n"
    "- If the user names a specific browser ('Chrome', 'Edge', 'Brave', 'Firefox'), pass `browser=\"chrome\"` "
    "(etc.) to `browser_navigate`/`browser_tabs` or use `app_launch` with the exact executable — never silently "
    "substitute a different browser.\n"
    "- Only pause for confirmation on genuinely destructive/irreversible actions or ambiguous requirements."
)

_STANDALONE_GREETING_RE = re.compile(
    r"^\s*(?:hi+|hey+|hello+|yo+|sup|good\s+(?:morning|afternoon|evening)|thanks?|thank\s+you|thx|cool|nice|awesome|bye+|gn|gm)[!.?,\s]*$",
    re.I,
)

_AFFIRMATIVE_CONTINUATION_RE = re.compile(
    r"^\s*(?:(?:u|you)\s+can\s+try|try\s+it|try\s+again|do\s+it|go\s+ahead|yes+|yep+|yeah+|yup+|"
    r"sure|ok+|okay|please\s+do|proceed|continue|run\s+it|open\s+it|check\s+(?:it|again)|fix\s+(?:it|that)|"
    r"show\s+me|let'?s\s+do\s+it|make\s+it\s+so|apply\s+it|go\s+for\s+it|please|plz|can\s+u\s+try|can\s+you\s+try|"
    r"go|yep\s+do\s+it|yes\s+please|ok\s+do\s+it|alright|sounds\s+good|bet|retry)[!.?,\s]*$",
    re.I,
)

_WORKSPACE_ACTION_RE = re.compile(
    r"\b(?:what\s+files|which\s+files|list\s+files|where\s+is|find\s+(?:the\s+)?file|show\s+me|"
    r"open\s+(?:it|this|the|in\s+(?:chrome|edge|brave|firefox|browser))|"
    r"in\s+(?:chrome|google\s+chrome|edge|microsoft\s+edge|brave|firefox)|"
    r"launch|start\s+(?:the\s+)?(?:app|server|chrome|edge)|"
    r"check\s+(?:if|whether|for|the|my|this|disk|chrome|files|tests?|logs?|status|error)|"
    r"fix|build|compile|run|execute|test|verify|create|write|edit|update|refactor|debug|delete|remove|install|inspect|read|search|website|page|html|script|code)\b",
    re.I,
)

_ANNOUNCE_ACTION_RE = re.compile(
    r"(?:^\s*|\n\s*)(?:"
    r"checking\b|let\s+me\s+(?:check|look|run|inspect|verify|find|locate|search|test|open|launch|read)|"
    r"looking\s+for\b|searching\s+for\b|locating\b|running\b|first[,\s]+i(?:'ll|\s+will)\s+(?:check|run|look|inspect|verify|find)|"
    r"i(?:'ll|\s+will)\s+(?:check|run|look|inspect|verify|find|locate|open|launch)\s+[^.\n]{1,80}\b(?:first|now)\b"
    r")",
    re.I,
)

_RUNNABLE_SCRIPT_FENCE_RE = re.compile(
    r"```(?:powershell|ps1|pwsh|bash|sh|shell|cmd|bat|python|py)\b[\s\S]+?```",
    re.I,
)

_LEAKED_TOOL_PAYLOAD_RE = re.compile(
    r"(?:<tool_call>|<function_call>|\"tool_calls\"\s*:\s*\[|<｜DSML｜function_calls>|\[TOOL_CALLS\])",
    re.I,
)

_USER_RUN_REQUEST_RE = re.compile(
    r"\b(?:give\s+me\s+a\s+(?:script|command|snippet)|show\s+(?:me\s+)?(?:the\s+)?(?:command|code|snippet)|"
    r"how\s+(?:do|can)\s+i\s+run|example\s+(?:script|command)|write\s+me\s+a\s+snippet\s+to\s+copy)\b",
    re.I,
)


def is_standalone_greeting(user_text: str) -> bool:
    return bool(_STANDALONE_GREETING_RE.match(str(user_text or "").strip()))


def extract_recent_context_for_routing(
    messages: Sequence[Mapping[str, Any]],
) -> tuple[str, bool, str]:
    """Return `(last_assistant_text, had_prior_tools, recent_pack_text)` from prior chat messages."""
    last_assistant = ""
    had_prior_tools = False
    snippets: list[str] = []

    for msg in reversed(messages):
        if not isinstance(msg, Mapping):
            continue
        role = str(msg.get("role") or "").strip().lower()
        if role == "system":
            continue
        if role == "tool" or msg.get("tool_calls"):
            had_prior_tools = True
        content_raw = msg.get("content")
        if isinstance(content_raw, str):
            text = content_raw.strip()
        elif isinstance(content_raw, Sequence):
            parts = [
                str(p.get("text") or "")
                for p in content_raw
                if isinstance(p, Mapping) and p.get("type") == "text"
            ]
            text = " ".join(parts).strip()
        else:
            text = ""
        if role == "assistant" and not last_assistant and text:
            last_assistant = text[:600]
            if "[tools used:" in text.lower() or "tool_calls" in str(msg):
                had_prior_tools = True
        if text and len(snippets) < 4:
            snippets.append(text[:500])
        if len(snippets) >= 4 and last_assistant:
            break

    return last_assistant, had_prior_tools, "\n".join(reversed(snippets))


def is_conversational_continuation(
    user_text: str,
    last_assistant_text: str = "",
    had_prior_tools: bool = False,
) -> bool:
    """Return True when `user_text` is a short affirmative or follow-up reply needing tools."""
    txt = str(user_text or "").strip()
    if not txt:
        return False
    if _AFFIRMATIVE_CONTINUATION_RE.match(txt):
        return True
    words = txt.split()
    if len(words) <= 10 and not is_standalone_greeting(txt):
        if "?" in str(last_assistant_text or ""):
            return True
        if had_prior_tools and re.search(
            r"\b(?:it|that|this|those|them|again|now|also|instead|still|more|next|too|chrome|edge|browser|file|folder)\b",
            txt,
            re.I,
        ):
            return True
    return False


def is_workspace_inspection_or_action(user_text: str, workspace_path: str = "") -> bool:
    """Return True for natural-language requests that should keep tools available."""
    txt = str(user_text or "").strip()
    if not txt or is_standalone_greeting(txt):
        return False
    if _WORKSPACE_ACTION_RE.search(txt):
        return True
    if str(workspace_path or "").strip() and len(txt.split()) >= 2 and not re.match(
        r"^\s*(?:what\s+is\s+the\s+capital|define\s+|who\s+(?:is|was)\s+|tell\s+me\s+a\s+joke)\b",
        txt,
        re.I,
    ):
        return bool(re.search(r"\b(?:this|here|folder|repo|project|workspace|app|site|page|file|code|bug|error)\b", txt, re.I))
    return False


def detect_fake_action_stall(
    content: str,
    *,
    tool_calls_count: int,
    allow_tools: bool,
    trust_mode: str = "full_auto",
    user_text: str = "",
) -> str | None:
    """Detect when a model announces an action + prints a script block instead of calling a tool."""
    if not allow_tools or tool_calls_count > 0:
        return None
    if str(trust_mode or "").strip().lower() == "plan":
        return None
    raw = str(content or "").strip()
    if not raw:
        return None
    if user_text and _USER_RUN_REQUEST_RE.search(user_text):
        return None

    has_script = bool(_RUNNABLE_SCRIPT_FENCE_RE.search(raw))
    has_leaked_call = bool(_LEAKED_TOOL_PAYLOAD_RE.search(raw))
    announces_action = bool(_ANNOUNCE_ACTION_RE.search(raw[:400]))

    if has_leaked_call or (announces_action and has_script):
        return (
            "[INTERNAL EXECUTION RECOVERY] You announced an action or emitted a script block instead of invoking a tool. "
            "Do NOT print commands for the user to run. Call the appropriate tool now (e.g. `shell_exec`, `fs_read`, "
            "`fs_list`, `fs_write`, `app_launch`, or `browser_navigate` with `browser=\"chrome\"` if Chrome was requested), "
            "verify the real output, and then report the completed result concisely."
        )
    if (
        str(trust_mode or "").strip().lower() == "full_auto"
        and announces_action
        and len(raw) <= 220
        and "?" not in raw
    ):
        return (
            "[INTERNAL EXECUTION RECOVERY] You stopped after saying you would check/run something without calling a tool. "
            "Invoke the tool now to perform the step and report the actual result."
        )
    return None


def filter_background_chat_noise(
    messages: Sequence[Mapping[str, Any]],
    *,
    thread_id: str = "default",
) -> list[dict[str, Any]]:
    """Strip autonomous background noise rows from `Main Chat` (`default`) views and LLM context."""
    tid = str(thread_id or "default").strip() or "default"
    if tid != "default":
        return [dict(m) for m in messages if isinstance(m, Mapping)]
    return [
        dict(m)
        for m in messages
        if isinstance(m, Mapping)
        and str(m.get("source") or "").strip().lower() not in BACKGROUND_CHAT_NOISE_SOURCES
    ]
